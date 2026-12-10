"""Deterministic multi-format schema and payload parsers.

Supports:
- JSON Schema ($schema / properties)
- Sample JSON payloads
- XML Schema (XSD) & sample XML payloads
- CSV headers + sample rows
- SQL DDL (CREATE TABLE)
- FIX tag=value messages (SOH or pipe delimited)
"""

from __future__ import annotations

import csv
import io
import json
import re
import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from app.schemas import DataType, NormalizedField, NormalizedSchema

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?$"
)
FIX_DATETIME_RE = re.compile(r"^\d{8}-\d{2}:\d{2}:\d{2}(?:\.\d+)?$")
FIX_DATE_RE = re.compile(r"^(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])$")
INT_RE = re.compile(r"^[+-]?\d+$")
DECIMAL_RE = re.compile(r"^[+-]?\d+\.\d+$")

NULL_MARKERS = {"", "null", "none", "n/a", "na", "nan", "nil"}

# Standard FIX tag dictionary covering common trading/execution fields
STANDARD_FIX_TAGS: dict[str, tuple[str, DataType | None]] = {
    "1": ("Account", "string"),
    "6": ("AvgPx", "decimal"),
    "8": ("BeginString", "string"),
    "9": ("BodyLength", "integer"),
    "10": ("CheckSum", "string"),
    "11": ("ClOrdID", "string"),
    "14": ("CumQty", "decimal"),
    "15": ("Currency", "string"),
    "17": ("ExecID", "string"),
    "21": ("HandlInst", "string"),
    "22": ("SecurityIDSource", "string"),
    "31": ("LastPx", "decimal"),
    "32": ("LastQty", "decimal"),
    "34": ("MsgSeqNum", "integer"),
    "35": ("MsgType", "string"),
    "37": ("OrderID", "string"),
    "38": ("OrderQty", "decimal"),
    "39": ("OrdStatus", "string"),
    "40": ("OrdType", "string"),
    "44": ("Price", "decimal"),
    "48": ("SecurityID", "string"),
    "49": ("SenderCompID", "string"),
    "52": ("SendingTime", "datetime"),
    "54": ("Side", "string"),
    "55": ("Symbol", "string"),
    "56": ("TargetCompID", "string"),
    "58": ("Text", "string"),
    "59": ("TimeInForce", "string"),
    "60": ("TransactTime", "datetime"),
    "64": ("SettlDate", "date"),
    "75": ("TradeDate", "date"),
    "100": ("ExDestination", "string"),
    "119": ("SettlCurrAmt", "decimal"),
    "120": ("SettlCurrency", "string"),
    "150": ("ExecType", "string"),
    "151": ("LeavesQty", "decimal"),
    "167": ("SecurityType", "string"),
    "207": ("SecurityExchange", "string"),
    "448": ("PartyID", "string"),
    "453": ("NoPartyIDs", "integer"),
}

XSD_TYPE_MAP: dict[str, DataType] = {
    "string": "string",
    "normalizedstring": "string",
    "token": "string",
    "nmtoken": "string",
    "id": "string",
    "anyuri": "string",
    "decimal": "decimal",
    "float": "float",
    "double": "float",
    "integer": "integer",
    "int": "integer",
    "long": "integer",
    "short": "integer",
    "byte": "integer",
    "positiveinteger": "integer",
    "nonnegativeinteger": "integer",
    "unsignedint": "integer",
    "unsignedlong": "integer",
    "boolean": "boolean",
    "date": "date",
    "datetime": "datetime",
    "datetimestamp": "datetime",
}


def _decimal_precision_scale(value: Decimal | str) -> tuple[int, int]:
    """Compute (total_digits, fractional_digits) from a Decimal or numeric string."""
    text = str(value).strip()
    if text.startswith(("+", "-")):
        text = text[1:]
    if "e" in text.lower():
        d = Decimal(str(value))
        text = format(d, "f").lstrip("+-")
    if "." in text:
        int_part, frac_part = text.split(".", 1)
        int_digits = len(int_part.lstrip("0")) or 1
        scale = len(frac_part)
        precision = int_digits + scale
        return precision, scale
    int_digits = len(text.lstrip("0")) or 1
    return int_digits, 0


def _infer_scalar_from_str(
    raw: str,
    *,
    allow_fix_dates: bool = False,
    parse_numeric_strings: bool = True,
) -> tuple[DataType, int | None, int | None, int | None]:
    """Infer (data_type, precision, scale, max_length) from a string value."""
    val = raw.strip()
    if not val:
        return "null", None, None, None
    lower = val.lower()
    if lower in ("true", "false"):
        return "boolean", None, None, None
    if ISO_DATETIME_RE.match(val) or (allow_fix_dates and FIX_DATETIME_RE.match(val)):
        return "datetime", None, None, None
    if ISO_DATE_RE.match(val) or (allow_fix_dates and FIX_DATE_RE.match(val)):
        return "date", None, None, None
    if parse_numeric_strings:
        if DECIMAL_RE.match(val):
            try:
                p, s = _decimal_precision_scale(Decimal(val))
                return "decimal", p, s, None
            except InvalidOperation:
                pass
        if INT_RE.match(val):
            # Preserve strings with leading zeros (e.g., "001234" account codes) as string
            stripped = val.lstrip("+-")
            if len(stripped) == 1 or not stripped.startswith("0"):
                return "integer", len(stripped), 0, None
    return "string", None, None, len(val)


def _merge_types(existing: DataType, incoming: DataType) -> DataType:
    """Widen two inferred data types cleanly."""
    if existing == incoming:
        return existing
    if existing in ("null", "unknown"):
        return incoming
    if incoming in ("null", "unknown"):
        return existing
    pair = {existing, incoming}
    if pair == {"integer", "decimal"}:
        return "decimal"
    if pair == {"integer", "float"} or pair == {"decimal", "float"}:
        return "float"
    if pair == {"date", "datetime"}:
        return "datetime"
    return "string"


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _scale_from_multiple_of(multiple_of: Any) -> int | None:
    try:
        d = Decimal(str(multiple_of)).normalize()
    except (InvalidOperation, ValueError):
        return None
    exp = d.as_tuple().exponent
    if isinstance(exp, int) and exp < 0:
        return -exp
    return 0


# ---------------------------------------------------------------------------
# 1. JSON Schema Parser
# ---------------------------------------------------------------------------


def _resolve_json_ref(root: dict[str, Any], ref: str) -> dict[str, Any]:
    if not ref.startswith("#/"):
        return {}
    parts = ref[2:].split("/")
    curr: Any = root
    for part in parts:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(curr, dict) and part in curr:
            curr = curr[part]
        else:
            return {}
    return curr if isinstance(curr, dict) else {}


def _map_json_schema_type(node: dict[str, Any]) -> tuple[DataType, bool]:
    raw_type = node.get("type")
    fmt = str(node.get("format", "")).lower()
    nullable = False

    # Handle anyOf / oneOf nullable union patterns
    for union_key in ("anyOf", "oneOf"):
        if union_key in node and isinstance(node[union_key], list):
            variants = [v for v in node[union_key] if isinstance(v, dict)]
            if any(v.get("type") == "null" for v in variants):
                nullable = True
            non_null = [v for v in variants if v.get("type") != "null"]
            if non_null and raw_type is None:
                inner_type, inner_null = _map_json_schema_type(non_null[0])
                return inner_type, (nullable or inner_null)

    if isinstance(raw_type, list):
        if "null" in raw_type:
            nullable = True
        non_null_types = [t for t in raw_type if t != "null"]
        primary = non_null_types[0] if non_null_types else "null"
    elif isinstance(raw_type, str):
        primary = raw_type
        if primary == "null":
            nullable = True
    elif "properties" in node:
        primary = "object"
    elif "items" in node:
        primary = "array"
    elif "enum" in node:
        primary = "string"
    else:
        primary = "unknown"

    if primary == "string":
        if fmt == "date":
            return "date", nullable
        if fmt in ("date-time", "datetime"):
            return "datetime", nullable
        return "string", nullable
    if primary == "integer":
        return "integer", nullable
    if primary == "number":
        if "multipleOf" in node or "x-scale" in node or fmt == "decimal":
            return "decimal", nullable
        return "decimal", nullable
    if primary == "boolean":
        return "boolean", nullable
    if primary == "array":
        return "array", nullable
    if primary == "object":
        return "object", nullable
    if primary == "null":
        return "null", True
    return "unknown", nullable


def _parse_json_schema(data: dict[str, Any], source_name: str) -> NormalizedSchema:
    fields: list[NormalizedField] = []

    def walk(
        node: dict[str, Any],
        path: str,
        is_required: bool,
        visited_refs: frozenset[str],
    ) -> None:
        if "$ref" in node and isinstance(node["$ref"], str):
            ref = node["$ref"]
            if ref in visited_refs:
                return
            resolved = _resolve_json_ref(data, ref)
            merged = {**resolved, **{k: v for k, v in node.items() if k != "$ref"}}
            walk(merged, path, is_required, visited_refs | {ref})
            return

        # Flatten anyOf/oneOf with single non-null branch
        for union_key in ("anyOf", "oneOf"):
            if union_key in node and isinstance(node[union_key], list):
                variants = [v for v in node[union_key] if isinstance(v, dict)]
                non_null = [v for v in variants if v.get("type") != "null"]
                has_null = any(v.get("type") == "null" for v in variants)
                if len(non_null) == 1:
                    merged = {**node}
                    merged.pop(union_key, None)
                    merged.update(non_null[0])
                    if has_null:
                        is_required = False
                    walk(merged, path, is_required, visited_refs)
                    return

        dtype, type_nullable = _map_json_schema_type(node)
        nullable = (not is_required) or type_nullable or bool(node.get("nullable", False))

        if dtype == "object" and isinstance(node.get("properties"), dict):
            req_set = set(node.get("required", []))
            for prop_name, prop_schema in node["properties"].items():
                if not isinstance(prop_schema, dict):
                    continue
                child_path = f"{path}.{prop_name}" if path else prop_name
                walk(prop_schema, child_path, prop_name in req_set, visited_refs)
            return

        if dtype == "array" and isinstance(node.get("items"), dict):
            item_schema = node["items"]
            item_path = f"{path}[]" if path else "[]"
            item_resolved = item_schema
            if "$ref" in item_schema and isinstance(item_schema["$ref"], str):
                ref = item_schema["$ref"]
                if ref not in visited_refs:
                    item_resolved = {
                        **_resolve_json_ref(data, ref),
                        **{k: v for k, v in item_schema.items() if k != "$ref"},
                    }
                    visited_refs = visited_refs | {ref}
            item_dtype, _ = _map_json_schema_type(item_resolved)
            if item_dtype == "object" and isinstance(item_resolved.get("properties"), dict):
                walk(item_resolved, item_path, is_required, visited_refs)
            else:
                walk(item_resolved, item_path, is_required, visited_refs)
            return

        if not path:
            return

        scale: int | None = None
        precision: int | None = None
        if "multipleOf" in node:
            scale = _scale_from_multiple_of(node["multipleOf"])
        if "x-scale" in node and isinstance(node["x-scale"], int):
            scale = node["x-scale"]
        if "x-precision" in node and isinstance(node["x-precision"], int):
            precision = node["x-precision"]

        max_length = node.get("maxLength") if isinstance(node.get("maxLength"), int) else None
        raw_enum = node.get("enum")
        enum_values = [str(v) for v in raw_enum if v is not None] if isinstance(raw_enum, list) else []
        sample_val = str(node["default"]) if "default" in node and node["default"] is not None else None
        if sample_val is None and isinstance(node.get("examples"), list) and node["examples"]:
            sample_val = str(node["examples"][0])

        fields.append(
            NormalizedField(
                path=path,
                data_type=dtype,
                nullable=nullable,
                precision=precision,
                scale=scale,
                max_length=max_length,
                enum_values=enum_values,
                sample_value=sample_val,
            )
        )

    walk(data, "", True, frozenset())
    return NormalizedSchema(
        source_name=source_name,
        detected_format="json_schema",
        fields=fields,
    )


# ---------------------------------------------------------------------------
# 2. Sample JSON Payload Parser
# ---------------------------------------------------------------------------


def _parse_json_payload(data: Any, source_name: str) -> NormalizedSchema:
    stats: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def record(
        path: str,
        dtype: DataType,
        *,
        is_null: bool = False,
        precision: int | None = None,
        scale: int | None = None,
        max_length: int | None = None,
        sample: str | None = None,
    ) -> None:
        if path not in stats:
            order.append(path)
            stats[path] = {
                "data_type": dtype,
                "nullable": is_null,
                "precision": precision,
                "scale": scale,
                "max_length": max_length,
                "sample_value": sample,
                "seen_count": 1,
            }
            return
        entry = stats[path]
        entry["seen_count"] += 1
        entry["data_type"] = _merge_types(entry["data_type"], dtype)
        if is_null:
            entry["nullable"] = True
        if precision is not None:
            entry["precision"] = (
                precision if entry["precision"] is None else max(entry["precision"], precision)
            )
        if scale is not None:
            entry["scale"] = scale if entry["scale"] is None else max(entry["scale"], scale)
        if max_length is not None:
            entry["max_length"] = (
                max_length
                if entry["max_length"] is None
                else max(entry["max_length"], max_length)
            )
        if entry["sample_value"] is None and sample is not None:
            entry["sample_value"] = sample

    def walk_value(val: Any, path: str) -> None:
        if val is None:
            if path:
                record(path, "null", is_null=True)
            return
        if isinstance(val, bool):
            record(path, "boolean", sample=str(val).lower())
            return
        if isinstance(val, int):
            p = len(str(abs(val)))
            record(path, "integer", precision=p, scale=0, sample=str(val))
            return
        if isinstance(val, Decimal):
            p, s = _decimal_precision_scale(val)
            record(path, "decimal", precision=p, scale=s, sample=str(val))
            return
        if isinstance(val, float):
            d = Decimal(str(val))
            p, s = _decimal_precision_scale(d)
            record(path, "decimal", precision=p, scale=s, sample=str(val))
            return
        if isinstance(val, str):
            # In JSON payloads, decimal strings with explicit decimal points (e.g. "1000.2500")
            # are treated as decimals; integer-like strings stay strings to avoid corrupting IDs.
            if ISO_DATETIME_RE.match(val.strip()):
                record(path, "datetime", sample=val)
            elif ISO_DATE_RE.match(val.strip()):
                record(path, "date", sample=val)
            elif DECIMAL_RE.match(val.strip()):
                p, s = _decimal_precision_scale(Decimal(val.strip()))
                record(path, "decimal", precision=p, scale=s, sample=val)
            else:
                record(path, "string", max_length=len(val), sample=val)
            return
        if isinstance(val, dict):
            if not val and path:
                record(path, "object")
                return
            for k, v in val.items():
                child_path = f"{path}.{k}" if path else str(k)
                walk_value(v, child_path)
            return
        if isinstance(val, list):
            if not val:
                if path:
                    record(path, "array", is_null=True)
                return
            item_path = f"{path}[]" if path else "[]"
            # Track missing keys across array of dicts for nullability
            dict_items = [item for item in val if isinstance(item, dict)]
            if dict_items and len(dict_items) == len(val):
                all_keys: list[str] = []
                for item in dict_items:
                    for k in item:
                        if k not in all_keys:
                            all_keys.append(k)
                for item in dict_items:
                    for k in all_keys:
                        child_path = f"{item_path}.{k}" if path else k
                        if k not in item:
                            record(child_path, "null", is_null=True)
                        else:
                            walk_value(item[k], child_path)
            else:
                for item in val:
                    walk_value(item, item_path)

    walk_value(data, "")

    fields = [
        NormalizedField(
            path=p,
            data_type=stats[p]["data_type"],
            nullable=stats[p]["nullable"],
            precision=stats[p]["precision"],
            scale=stats[p]["scale"],
            max_length=stats[p]["max_length"] if stats[p]["data_type"] == "string" else None,
            sample_value=stats[p]["sample_value"],
        )
        for p in order
    ]
    return NormalizedSchema(
        source_name=source_name,
        detected_format="json_payload",
        fields=fields,
    )


# ---------------------------------------------------------------------------
# 3. XML Schema (XSD) & Sample XML Payload Parser
# ---------------------------------------------------------------------------


def _parse_xsd(root: ET.Element, source_name: str) -> NormalizedSchema:
    simple_types: dict[str, ET.Element] = {}
    complex_types: dict[str, ET.Element] = {}

    for child in root:
        tag = _strip_ns(child.tag)
        tname = child.attrib.get("name")
        if not tname:
            continue
        if tag == "simpleType":
            simple_types[tname] = child
        elif tag == "complexType":
            complex_types[tname] = child

    fields: list[NormalizedField] = []

    def strip_prefix(type_ref: str | None) -> str:
        if not type_ref:
            return ""
        return type_ref.split(":", 1)[-1]

    def extract_restriction(
        restr: ET.Element,
    ) -> tuple[DataType, int | None, int | None, int | None, list[str]]:
        base_name = strip_prefix(restr.attrib.get("base")).lower()
        dtype: DataType = XSD_TYPE_MAP.get(base_name, "string")
        precision: int | None = None
        scale: int | None = None
        max_length: int | None = None
        enums: list[str] = []

        for facet in restr:
            ftag = _strip_ns(facet.tag)
            fval = facet.attrib.get("value")
            if fval is None:
                continue
            if ftag == "totalDigits" and fval.isdigit():
                precision = int(fval)
            elif ftag == "fractionDigits" and fval.isdigit():
                scale = int(fval)
            elif ftag in ("maxLength", "length") and fval.isdigit():
                max_length = int(fval)
            elif ftag == "enumeration":
                enums.append(fval)
        return dtype, precision, scale, max_length, enums

    def resolve_simple(
        st_elem: ET.Element,
    ) -> tuple[DataType, int | None, int | None, int | None, list[str]]:
        for child in st_elem:
            if _strip_ns(child.tag) == "restriction":
                return extract_restriction(child)
        return "string", None, None, None, []

    def walk_complex(ct_elem: ET.Element, prefix_path: str, visited: frozenset[str]) -> None:
        for child in ct_elem:
            ctag = _strip_ns(child.tag)
            if ctag in ("sequence", "all", "choice"):
                for sub in child:
                    if _strip_ns(sub.tag) == "element":
                        walk_element(sub, prefix_path, visited)
                    elif _strip_ns(sub.tag) in ("sequence", "all", "choice"):
                        walk_complex(sub, prefix_path, visited)
            elif ctag == "attribute":
                attr_name = child.attrib.get("name")
                if not attr_name:
                    continue
                attr_path = f"{prefix_path}/@{attr_name}" if prefix_path else f"@{attr_name}"
                nullable = child.attrib.get("use", "optional") != "required"
                type_attr = strip_prefix(child.attrib.get("type"))
                dtype: DataType = "string"
                precision = scale = max_length = None
                enums: list[str] = []
                if type_attr in simple_types:
                    dtype, precision, scale, max_length, enums = resolve_simple(
                        simple_types[type_attr]
                    )
                elif type_attr.lower() in XSD_TYPE_MAP:
                    dtype = XSD_TYPE_MAP[type_attr.lower()]
                else:
                    for sub in child:
                        if _strip_ns(sub.tag) == "simpleType":
                            dtype, precision, scale, max_length, enums = resolve_simple(sub)
                fields.append(
                    NormalizedField(
                        path=attr_path,
                        data_type=dtype,
                        nullable=nullable,
                        precision=precision,
                        scale=scale,
                        max_length=max_length,
                        enum_values=enums,
                    )
                )
            elif ctag == "simpleContent":
                for sub in child:
                    if _strip_ns(sub.tag) in ("extension", "restriction"):
                        walk_complex(sub, prefix_path, visited)
            elif ctag == "complexContent":
                for sub in child:
                    if _strip_ns(sub.tag) in ("extension", "restriction"):
                        base = strip_prefix(sub.attrib.get("base"))
                        if base in complex_types and base not in visited:
                            walk_complex(complex_types[base], prefix_path, visited | {base})
                        walk_complex(sub, prefix_path, visited)

    def walk_element(elem: ET.Element, parent_path: str, visited: frozenset[str]) -> None:
        ename = elem.attrib.get("name")
        if not ename:
            return
        curr_path = f"{parent_path}/{ename}" if parent_path else ename
        min_occurs = elem.attrib.get("minOccurs", "1")
        nillable = elem.attrib.get("nillable", "false").lower() == "true"
        nullable = (min_occurs == "0") or nillable

        type_attr = strip_prefix(elem.attrib.get("type"))

        # Check inline complexType or simpleType
        inline_ct = next((c for c in elem if _strip_ns(c.tag) == "complexType"), None)
        inline_st = next((c for c in elem if _strip_ns(c.tag) == "simpleType"), None)

        if inline_ct is not None:
            walk_complex(inline_ct, curr_path, visited)
            return
        if type_attr in complex_types and type_attr not in visited:
            walk_complex(complex_types[type_attr], curr_path, visited | {type_attr})
            return

        dtype: DataType = "string"
        precision = scale = max_length = None
        enums: list[str] = []

        if inline_st is not None:
            dtype, precision, scale, max_length, enums = resolve_simple(inline_st)
        elif type_attr in simple_types:
            dtype, precision, scale, max_length, enums = resolve_simple(simple_types[type_attr])
        elif type_attr.lower() in XSD_TYPE_MAP:
            dtype = XSD_TYPE_MAP[type_attr.lower()]
        else:
            dtype = "unknown"

        fields.append(
            NormalizedField(
                path=curr_path,
                data_type=dtype,
                nullable=nullable,
                precision=precision,
                scale=scale,
                max_length=max_length,
                enum_values=enums,
            )
        )

    for child in root:
        if _strip_ns(child.tag) == "element":
            walk_element(child, "", frozenset())

    return NormalizedSchema(
        source_name=source_name,
        detected_format="xml_xsd",
        fields=fields,
    )


def _parse_xml_payload(root: ET.Element, source_name: str) -> NormalizedSchema:
    stats: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def record(
        path: str,
        dtype: DataType,
        *,
        is_null: bool = False,
        precision: int | None = None,
        scale: int | None = None,
        max_length: int | None = None,
        sample: str | None = None,
    ) -> None:
        if path not in stats:
            order.append(path)
            stats[path] = {
                "data_type": dtype,
                "nullable": is_null,
                "precision": precision,
                "scale": scale,
                "max_length": max_length,
                "sample_value": sample,
            }
            return
        entry = stats[path]
        entry["data_type"] = _merge_types(entry["data_type"], dtype)
        if is_null:
            entry["nullable"] = True
        if precision is not None:
            entry["precision"] = (
                precision if entry["precision"] is None else max(entry["precision"], precision)
            )
        if scale is not None:
            entry["scale"] = scale if entry["scale"] is None else max(entry["scale"], scale)
        if max_length is not None:
            entry["max_length"] = (
                max_length
                if entry["max_length"] is None
                else max(entry["max_length"], max_length)
            )
        if entry["sample_value"] is None and sample is not None:
            entry["sample_value"] = sample

    def walk(elem: ET.Element, parent_path: str) -> None:
        tag = _strip_ns(elem.tag)
        curr_path = f"{parent_path}/{tag}" if parent_path else tag

        for attr_k, attr_v in elem.attrib.items():
            clean_attr = _strip_ns(attr_k)
            if clean_attr in ("schemaLocation", "nil"):
                continue
            attr_path = f"{curr_path}/@{clean_attr}"
            dtype, p, s, ml = _infer_scalar_from_str(attr_v)
            record(
                attr_path,
                dtype,
                is_null=(dtype == "null"),
                precision=p,
                scale=s,
                max_length=ml,
                sample=attr_v,
            )

        children = list(elem)
        if children:
            for ch in children:
                walk(ch, curr_path)
        else:
            text = (elem.text or "").strip()
            if not text:
                record(curr_path, "null", is_null=True)
            else:
                dtype, p, s, ml = _infer_scalar_from_str(text)
                record(
                    curr_path,
                    dtype,
                    is_null=False,
                    precision=p,
                    scale=s,
                    max_length=ml,
                    sample=text,
                )

    walk(root, "")
    fields = [
        NormalizedField(
            path=p,
            data_type=stats[p]["data_type"],
            nullable=stats[p]["nullable"],
            precision=stats[p]["precision"],
            scale=stats[p]["scale"],
            max_length=stats[p]["max_length"] if stats[p]["data_type"] == "string" else None,
            sample_value=stats[p]["sample_value"],
        )
        for p in order
    ]
    return NormalizedSchema(
        source_name=source_name,
        detected_format="xml_payload",
        fields=fields,
    )


# ---------------------------------------------------------------------------
# 4. SQL DDL Parser
# ---------------------------------------------------------------------------


def _split_sql_columns(body: str) -> list[str]:
    """Split a CREATE TABLE body on top-level commas (respecting parens and quotes)."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote: str | None = None

    for ch in body:
        if in_quote:
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            chunk = "".join(buf).strip()
            if chunk:
                parts.append(chunk)
            buf = []
        else:
            buf.append(ch)

    trailing = "".join(buf).strip()
    if trailing:
        parts.append(trailing)
    return parts


def _parse_sql_type(type_expr: str) -> tuple[DataType, int | None, int | None, int | None, list[str]]:
    expr = type_expr.strip()
    upper = expr.upper()

    # ENUM('A', 'B')
    enum_match = re.match(r"^ENUM\s*\((.+)\)", expr, re.IGNORECASE | re.DOTALL)
    if enum_match:
        vals = re.findall(r"'([^']*)'", enum_match.group(1))
        return "string", None, None, None, vals

    # DECIMAL(18, 6) / NUMERIC(18, 6) / NUMBER(18, 6)
    dec_match = re.match(
        r"^(?:DECIMAL|NUMERIC|NUMBER|DEC|MONEY)\s*(?:\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?",
        upper,
    )
    if dec_match:
        prec = int(dec_match.group(1)) if dec_match.group(1) else None
        scale = int(dec_match.group(2)) if dec_match.group(2) else (0 if prec is not None else None)
        return "decimal", prec, scale, None, []

    # VARCHAR(64) / NVARCHAR(64) / CHAR(3) / CHARACTER VARYING(64) / TEXT / UUID
    str_match = re.match(
        r"^(?:N?VARCHAR2?|N?CHAR|CHARACTER\s+VARYING|CHARACTER|TEXT|CLOB|UUID|STRING)\s*(?:\(\s*(\d+)\s*\))?",
        upper,
    )
    if str_match:
        max_len = int(str_match.group(1)) if str_match.group(1) else None
        return "string", None, None, max_len, []

    if re.match(r"^(?:TIMESTAMP|DATETIME|TIMESTAMPTZ|SMALLDATETIME)", upper):
        return "datetime", None, None, None, []
    if re.match(r"^DATE\b", upper):
        return "date", None, None, None, []
    if re.match(r"^(?:BIGINT|SMALLINT|TINYINT|MEDIUMINT|INT2|INT4|INT8|INTEGER|INT|SERIAL|BIGSERIAL)\b", upper):
        return "integer", None, None, None, []
    if re.match(r"^(?:DOUBLE\s+PRECISION|DOUBLE|FLOAT|REAL|BINARY_DOUBLE|BINARY_FLOAT)\b", upper):
        return "float", None, None, None, []
    if re.match(r"^(?:BOOLEAN|BOOL|BIT)\b", upper):
        return "boolean", None, None, None, []
    if re.match(r"^(?:JSONB?|STRUCT|VARIANT)\b", upper):
        return "object", None, None, None, []
    if re.match(r"^ARRAY\b", upper):
        return "array", None, None, None, []

    return "unknown", None, None, None, []


def _parse_sql_ddl(text: str, source_name: str) -> NormalizedSchema:
    # Remove single-line and block SQL comments
    cleaned = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    cleaned = re.sub(r"--[^\n]*", "", cleaned)

    table_header_re = re.compile(
        r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\"`\[\]\w\.]+)\s*\(",
        re.IGNORECASE,
    )

    fields: list[NormalizedField] = []
    pos = 0
    while True:
        match = table_header_re.search(cleaned, pos)
        if not match:
            break
        raw_table_name = match.group(1).strip('"`[]')
        table_name = raw_table_name.split(".")[-1]
        start_paren = match.end() - 1

        # Find matching closing parenthesis
        depth = 0
        end_idx = len(cleaned)
        in_quote: str | None = None
        for idx in range(start_paren, len(cleaned)):
            ch = cleaned[idx]
            if in_quote:
                if ch == in_quote:
                    in_quote = None
                continue
            if ch in ("'", '"', "`"):
                in_quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    end_idx = idx
                    break
        body = cleaned[start_paren + 1 : end_idx]
        pos = end_idx + 1

        for col_def in _split_sql_columns(body):
            first_word = col_def.split()[0].upper() if col_def.split() else ""
            if first_word in (
                "PRIMARY",
                "FOREIGN",
                "CONSTRAINT",
                "UNIQUE",
                "CHECK",
                "INDEX",
                "KEY",
                "FULLTEXT",
                "SPATIAL",
            ):
                continue

            col_match = re.match(r"^[\"`\[]?([\w$]+)[\"`\]]?\s+(.+)$", col_def, re.DOTALL)
            if not col_match:
                continue
            col_name = col_match.group(1)
            rest = col_match.group(2).strip()

            # Extract type expression (handles multi-word types like CHARACTER VARYING(50) / DOUBLE PRECISION / DECIMAL(18,6))
            type_match = re.match(
                r"^((?:CHARACTER\s+VARYING|DOUBLE\s+PRECISION|TIMESTAMP\s+WITH(?:OUT)?\s+TIME\s+ZONE|ENUM|[\w]+)(?:\s*\([^)]*\))?)",
                rest,
                re.IGNORECASE,
            )
            if not type_match:
                continue
            type_expr = type_match.group(1)
            constraints = rest[type_match.end() :]

            dtype, precision, scale, max_length, enum_vals = _parse_sql_type(type_expr)

            # Inline CHECK (... IN ('A', 'B'))
            check_in = re.search(r"IN\s*\(([^)]+)\)", constraints, re.IGNORECASE)
            if check_in and not enum_vals:
                enum_vals = re.findall(r"'([^']*)'", check_in.group(1))

            not_null = bool(
                re.search(r"\bNOT\s+NULL\b", constraints, re.IGNORECASE)
                or re.search(r"\bPRIMARY\s+KEY\b", constraints, re.IGNORECASE)
            )
            default_match = re.search(r"\bDEFAULT\s+('[^']*'|[^\s,]+)", constraints, re.IGNORECASE)
            sample_val = default_match.group(1).strip("'") if default_match else None

            fields.append(
                NormalizedField(
                    path=f"{table_name}.{col_name}",
                    data_type=dtype,
                    nullable=not not_null,
                    precision=precision,
                    scale=scale,
                    max_length=max_length,
                    enum_values=enum_vals,
                    sample_value=sample_val,
                )
            )

    return NormalizedSchema(
        source_name=source_name,
        detected_format="sql_ddl",
        fields=fields,
    )


# ---------------------------------------------------------------------------
# 5. FIX Tag=Value Parser
# ---------------------------------------------------------------------------


def _parse_fix_messages(text: str, source_name: str) -> NormalizedSchema:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    stats: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    msg_count = 0

    for line in lines:
        if "\x01" in line:
            pairs = [p for p in line.split("\x01") if "=" in p]
        elif "^A" in line:
            pairs = [p for p in line.split("^A") if "=" in p]
        elif "|" in line:
            pairs = [p for p in line.split("|") if "=" in p]
        else:
            pairs = [p for p in line.split() if "=" in p]

        if not pairs:
            continue
        msg_count += 1
        seen_in_msg: set[str] = set()

        for pair in pairs:
            tag_num, _, value = pair.partition("=")
            tag_num = tag_num.strip()
            value = value.strip()
            if not tag_num.isdigit():
                continue

            if tag_num in STANDARD_FIX_TAGS:
                tag_name, hint_type = STANDARD_FIX_TAGS[tag_num]
                path = f"FIX.{tag_num}_{tag_name}"
            else:
                hint_type = None
                path = f"FIX.{tag_num}_CustomTag{tag_num}"

            seen_in_msg.add(path)
            inferred_type, p, s, ml = _infer_scalar_from_str(value, allow_fix_dates=True)

            # Respect standard FIX semantic type hints (e.g. Price/Qty as decimal even when "100")
            dtype = inferred_type
            if hint_type == "decimal" and inferred_type in ("integer", "decimal"):
                dtype = "decimal"
                if p is None and INT_RE.match(value):
                    p, s = _decimal_precision_scale(Decimal(value))
            elif hint_type == "string":
                dtype = "string"
                p, s = None, None
                ml = len(value)
            elif hint_type in ("date", "datetime", "integer"):
                dtype = hint_type

            if path not in stats:
                order.append(path)
                stats[path] = {
                    "data_type": dtype,
                    "nullable": value == "",
                    "precision": p,
                    "scale": s,
                    "max_length": ml if dtype == "string" else None,
                    "sample_value": value or None,
                    "present_count": 1,
                }
            else:
                entry = stats[path]
                entry["present_count"] += 1
                entry["data_type"] = _merge_types(entry["data_type"], dtype)
                if not value:
                    entry["nullable"] = True
                if p is not None:
                    entry["precision"] = p if entry["precision"] is None else max(entry["precision"], p)
                if s is not None:
                    entry["scale"] = s if entry["scale"] is None else max(entry["scale"], s)
                if ml is not None and entry["data_type"] == "string":
                    entry["max_length"] = ml if entry["max_length"] is None else max(entry["max_length"], ml)

    fields: list[NormalizedField] = []
    for path in order:
        entry = stats[path]
        nullable = entry["nullable"] or (msg_count > 1 and entry["present_count"] < msg_count)
        fields.append(
            NormalizedField(
                path=path,
                data_type=entry["data_type"],
                nullable=nullable,
                precision=entry["precision"],
                scale=entry["scale"],
                max_length=entry["max_length"] if entry["data_type"] == "string" else None,
                sample_value=entry["sample_value"],
            )
        )

    return NormalizedSchema(
        source_name=source_name,
        detected_format="fix_tag_value",
        fields=fields,
    )


# ---------------------------------------------------------------------------
# 6. CSV Header + Sample Rows Parser
# ---------------------------------------------------------------------------


def _parse_csv(text: str, source_name: str) -> NormalizedSchema:
    sample_block = "\n".join(text.splitlines()[:10])
    try:
        dialect = csv.Sniffer().sniff(sample_block, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel

    reader = csv.reader(io.StringIO(text), dialect=dialect)
    rows = [row for row in reader if any(cell.strip() for cell in row)]
    if not rows:
        return NormalizedSchema(source_name=source_name, detected_format="csv", fields=[])

    headers = [h.strip() for h in rows[0]]
    data_rows = rows[1:]
    fields: list[NormalizedField] = []

    for col_idx, col_name in enumerate(headers):
        if not col_name:
            continue
        col_type: DataType = "unknown"
        nullable = len(data_rows) == 0
        precision: int | None = None
        scale: int | None = None
        max_len: int | None = None
        sample_val: str | None = None

        for row in data_rows:
            cell = row[col_idx].strip() if col_idx < len(row) else ""
            if cell.lower() in NULL_MARKERS:
                nullable = True
                continue
            if sample_val is None:
                sample_val = cell
            dtype, p, s, ml = _infer_scalar_from_str(cell)
            col_type = _merge_types(col_type, dtype)
            if p is not None:
                precision = p if precision is None else max(precision, p)
            if s is not None:
                scale = s if scale is None else max(scale, s)
            if ml is not None:
                max_len = ml if max_len is None else max(max_len, ml)
            else:
                max_len = len(cell) if max_len is None else max(max_len, len(cell))

        fields.append(
            NormalizedField(
                path=col_name,
                data_type=col_type,
                nullable=nullable,
                precision=precision if col_type in ("decimal", "integer") else None,
                scale=scale if col_type in ("decimal", "integer") else None,
                max_length=max_len if col_type == "string" else None,
                sample_value=sample_val,
            )
        )

    return NormalizedSchema(
        source_name=source_name,
        detected_format="csv",
        fields=fields,
    )


# ---------------------------------------------------------------------------
# Auto-Detection Entry Point
# ---------------------------------------------------------------------------


def _looks_like_fix(text: str) -> bool:
    stripped = text.strip()
    if "8=FIX" in stripped:
        return True
    first_line = stripped.splitlines()[0] if stripped else ""
    delim = "\x01" if "\x01" in first_line else ("|" if "|" in first_line else None)
    if delim:
        parts = [p for p in first_line.split(delim) if p]
        tag_eq = sum(1 for p in parts if re.match(r"^\d+=.*$", p))
        if tag_eq >= 3:
            return True
    return False


def _looks_like_sql_ddl(text: str) -> bool:
    return bool(
        re.search(
            r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?TABLE\b",
            text,
            re.IGNORECASE,
        )
    )


def _is_json_schema_doc(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if "$schema" in obj:
        return True
    return bool(
        "properties" in obj
        and isinstance(obj["properties"], dict)
        and (
            obj.get("type") == "object"
            or "required" in obj
            or "$defs" in obj
            or "definitions" in obj
        )
    )


def parse_artifact(
    file_path: Path | None = None,
    raw_text: str | None = None,
    name: str = "artifact",
) -> NormalizedSchema:
    """Auto-detect schema/payload format and parse into a deterministic NormalizedSchema."""
    if file_path is not None:
        path_obj = Path(file_path)
        content = path_obj.read_text(encoding="utf-8")
        source_name = path_obj.name if name == "artifact" else name
        suffix = path_obj.suffix.lower()
    elif raw_text is not None:
        content = raw_text
        source_name = name
        suffix = Path(name).suffix.lower() if "." in name else ""
    else:
        raise ValueError("Either file_path or raw_text must be provided.")

    stripped = content.strip()
    if not stripped:
        raise ValueError(f"Input artifact '{source_name}' is empty.")

    # 1. FIX tag=value
    if suffix == ".fix" or _looks_like_fix(stripped):
        return _parse_fix_messages(stripped, source_name)

    # 2. JSON Schema or JSON Payload
    if stripped.startswith(("{", "[")):
        try:
            parsed_json = json.loads(stripped, parse_float=Decimal)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in '{source_name}': {exc}") from exc
        if _is_json_schema_doc(parsed_json):
            return _parse_json_schema(parsed_json, source_name)
        return _parse_json_payload(parsed_json, source_name)

    # 3. XML / XSD
    if stripped.startswith("<") or suffix in (".xml", ".xsd"):
        try:
            xml_root = ET.fromstring(stripped)
        except ET.ParseError as exc:
            raise ValueError(f"Invalid XML/XSD in '{source_name}': {exc}") from exc
        if _strip_ns(xml_root.tag) == "schema" or suffix == ".xsd":
            return _parse_xsd(xml_root, source_name)
        return _parse_xml_payload(xml_root, source_name)

    # 4. SQL DDL
    if suffix == ".sql" or _looks_like_sql_ddl(stripped):
        return _parse_sql_ddl(stripped, source_name)

    # 5. CSV fallback
    if suffix == ".csv" or ("," in stripped.splitlines()[0] or ";" in stripped.splitlines()[0]):
        return _parse_csv(stripped, source_name)

    raise ValueError(
        f"Unable to detect supported schema/payload format for '{source_name}'. "
        "Supported formats: JSON Schema, JSON payload, XML/XSD, CSV, SQL DDL, FIX tag=value."
    )
