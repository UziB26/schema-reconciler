"""Deterministic structural diff engine for normalized financial schemas."""

from __future__ import annotations

from app.schemas import NormalizedField, NormalizedSchema, RawFieldDiff

# Type transitions that do not inherently lose data or break downstream numeric contracts
SAFE_TYPE_WIDENINGS: set[tuple[str, str]] = {
    ("integer", "decimal"),
    ("date", "datetime"),
    ("null", "string"),
    ("null", "integer"),
    ("null", "decimal"),
    ("null", "float"),
    ("null", "boolean"),
    ("null", "date"),
    ("null", "datetime"),
    ("unknown", "string"),
}


def format_field_spec(field: NormalizedField) -> str:
    """Format a NormalizedField into a concise human-readable type specification."""
    type_part = field.data_type
    if field.precision is not None and field.scale is not None:
        type_part = f"{field.data_type}({field.precision},{field.scale})"
    elif field.precision is not None:
        type_part = f"{field.data_type}({field.precision})"
    elif field.scale is not None:
        type_part = f"{field.data_type}(scale={field.scale})"
    elif field.max_length is not None:
        type_part = f"{field.data_type}({field.max_length})"

    parts = [type_part, "NULL" if field.nullable else "NOT NULL"]
    if field.enum_values:
        joined = ",".join(field.enum_values[:6])
        suffix = ",..." if len(field.enum_values) > 6 else ""
        parts.append(f"enum=[{joined}{suffix}]")
    return " ".join(parts)


def _is_precision_narrowed(src: NormalizedField, tgt: NormalizedField) -> bool:
    """Return True if numeric precision, scale, or integer-digit capacity decreased."""
    if src.scale is not None and tgt.scale is not None and tgt.scale < src.scale:
        return True
    if src.precision is not None and tgt.precision is not None:
        if tgt.precision < src.precision:
            return True
        if src.scale is not None and tgt.scale is not None:
            src_int_digits = src.precision - src.scale
            tgt_int_digits = tgt.precision - tgt.scale
            if tgt_int_digits < src_int_digits:
                return True
    return False


def _is_enum_restricted(src: NormalizedField, tgt: NormalizedField) -> bool:
    """Return True if previously accepted enum values are no longer allowed in target."""
    if not tgt.enum_values:
        return False
    if not src.enum_values:
        return True
    removed_values = set(src.enum_values) - set(tgt.enum_values)
    return bool(removed_values)


def compute_structural_diff(
    source: NormalizedSchema,
    target: NormalizedSchema,
) -> list[RawFieldDiff]:
    """Deterministically compare source and target NormalizedSchemas field-by-field."""
    source_map = {f.path: f for f in source.fields}
    target_map = {f.path: f for f in target.fields}

    diffs: list[RawFieldDiff] = []

    for sf in source.fields:
        tf = target_map.get(sf.path)
        old_spec = format_field_spec(sf)

        if tf is None:
            diffs.append(
                RawFieldDiff(
                    change_type="removed",
                    source_path=sf.path,
                    target_path=None,
                    old_spec=old_spec,
                    new_spec="MISSING",
                    is_breaking_mechanically=True,
                )
            )
            continue

        new_spec = format_field_spec(tf)
        field_diffs: list[RawFieldDiff] = []

        if sf.data_type != tf.data_type:
            is_safe = (sf.data_type, tf.data_type) in SAFE_TYPE_WIDENINGS
            field_diffs.append(
                RawFieldDiff(
                    change_type="type_changed",
                    source_path=sf.path,
                    target_path=tf.path,
                    old_spec=old_spec,
                    new_spec=new_spec,
                    is_breaking_mechanically=not is_safe,
                )
            )

        if _is_precision_narrowed(sf, tf):
            field_diffs.append(
                RawFieldDiff(
                    change_type="precision_narrowed",
                    source_path=sf.path,
                    target_path=tf.path,
                    old_spec=old_spec,
                    new_spec=new_spec,
                    is_breaking_mechanically=True,
                )
            )

        if sf.nullable and not tf.nullable:
            field_diffs.append(
                RawFieldDiff(
                    change_type="nullability_tightened",
                    source_path=sf.path,
                    target_path=tf.path,
                    old_spec=old_spec,
                    new_spec=new_spec,
                    is_breaking_mechanically=True,
                )
            )

        if (
            sf.max_length is not None
            and tf.max_length is not None
            and tf.max_length < sf.max_length
        ):
            field_diffs.append(
                RawFieldDiff(
                    change_type="length_shortened",
                    source_path=sf.path,
                    target_path=tf.path,
                    old_spec=old_spec,
                    new_spec=new_spec,
                    is_breaking_mechanically=True,
                )
            )

        if _is_enum_restricted(sf, tf):
            field_diffs.append(
                RawFieldDiff(
                    change_type="enum_restricted",
                    source_path=sf.path,
                    target_path=tf.path,
                    old_spec=old_spec,
                    new_spec=new_spec,
                    is_breaking_mechanically=True,
                )
            )

        if field_diffs:
            diffs.extend(field_diffs)
        else:
            diffs.append(
                RawFieldDiff(
                    change_type="unchanged",
                    source_path=sf.path,
                    target_path=tf.path,
                    old_spec=old_spec,
                    new_spec=new_spec,
                    is_breaking_mechanically=False,
                )
            )

    for tf in target.fields:
        if tf.path not in source_map:
            diffs.append(
                RawFieldDiff(
                    change_type="added",
                    source_path=None,
                    target_path=tf.path,
                    old_spec="MISSING",
                    new_spec=format_field_spec(tf),
                    is_breaking_mechanically=not tf.nullable,
                )
            )

    return diffs
