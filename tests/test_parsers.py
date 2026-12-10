"""Unit tests for multi-format deterministic schema and payload parsers."""

from __future__ import annotations

from app.parsers import parse_artifact


def test_parse_json_schema_with_refs_enums_and_scale() -> None:
    schema_text = """
    {
      "$schema": "https://json-schema.org/draft/2020-12/schema",
      "type": "object",
      "required": ["tradeId", "fxRate", "status"],
      "$defs": {
        "Counterparty": {
          "type": "object",
          "required": ["lei"],
          "properties": {
            "lei": {"type": "string", "maxLength": 20}
          }
        }
      },
      "properties": {
        "tradeId": {"type": "string", "maxLength": 36},
        "fxRate": {"type": "number", "multipleOf": 0.000001},
        "tradeDate": {"type": "string", "format": "date"},
        "status": {"type": "string", "enum": ["NEW", "AMENDED", "CANCELLED"]},
        "counterparty": {"$ref": "#/$defs/Counterparty"}
      }
    }
    """
    parsed = parse_artifact(raw_text=schema_text, name="trade.schema.json")
    assert parsed.detected_format == "json_schema"
    by_path = {f.path: f for f in parsed.fields}

    assert by_path["tradeId"].data_type == "string"
    assert by_path["tradeId"].nullable is False
    assert by_path["tradeId"].max_length == 36

    assert by_path["fxRate"].data_type == "decimal"
    assert by_path["fxRate"].scale == 6
    assert by_path["fxRate"].nullable is False

    assert by_path["tradeDate"].data_type == "date"
    assert by_path["tradeDate"].nullable is True

    assert by_path["status"].enum_values == ["NEW", "AMENDED", "CANCELLED"]
    assert by_path["counterparty.lei"].max_length == 20
    assert by_path["counterparty.lei"].nullable is False


def test_parse_nested_json_payload_preserves_decimal_scale_and_dates() -> None:
    payload_text = """
    {
      "trade": {
        "id": "TRD-9001",
        "tradeDate": "2026-03-15",
        "executedAt": "2026-03-15T14:30:00Z",
        "legs": [
          {"notionalAmount": 1250000.5000, "fxRate": "1.084525", "currency": "EUR"},
          {"notionalAmount": 250000.00, "fxRate": "1.0845", "currency": "USD", "notes": null}
        ]
      }
    }
    """
    parsed = parse_artifact(raw_text=payload_text, name="sample_trade.json")
    assert parsed.detected_format == "json_payload"
    by_path = {f.path: f for f in parsed.fields}

    assert by_path["trade.tradeDate"].data_type == "date"
    assert by_path["trade.executedAt"].data_type == "datetime"

    notional = by_path["trade.legs[].notionalAmount"]
    assert notional.data_type == "decimal"
    assert notional.scale == 4
    assert notional.precision == 11

    fx_rate = by_path["trade.legs[].fxRate"]
    assert fx_rate.data_type == "decimal"
    assert fx_rate.scale == 6

    assert by_path["trade.legs[].notes"].nullable is True


def test_parse_xsd_with_fraction_digits_and_enumerations() -> None:
    xsd_text = """<?xml version="1.0" encoding="UTF-8"?>
    <xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
      <xs:simpleType name="RateType">
        <xs:restriction base="xs:decimal">
          <xs:totalDigits value="18"/>
          <xs:fractionDigits value="6"/>
        </xs:restriction>
      </xs:simpleType>
      <xs:simpleType name="SideType">
        <xs:restriction base="xs:string">
          <xs:enumeration value="BUY"/>
          <xs:enumeration value="SELL"/>
        </xs:restriction>
      </xs:simpleType>
      <xs:element name="Trade">
        <xs:complexType>
          <xs:sequence>
            <xs:element name="TradeDate" type="xs:date"/>
            <xs:element name="Rate" type="RateType"/>
            <xs:element name="Side" type="SideType" minOccurs="0"/>
          </xs:sequence>
          <xs:attribute name="currency" type="xs:string" use="required"/>
        </xs:complexType>
      </xs:element>
    </xs:schema>
    """
    parsed = parse_artifact(raw_text=xsd_text, name="trade.xsd")
    assert parsed.detected_format == "xml_xsd"
    by_path = {f.path: f for f in parsed.fields}

    assert by_path["Trade/TradeDate"].data_type == "date"
    assert by_path["Trade/TradeDate"].nullable is False

    assert by_path["Trade/Rate"].data_type == "decimal"
    assert by_path["Trade/Rate"].precision == 18
    assert by_path["Trade/Rate"].scale == 6

    assert by_path["Trade/Side"].enum_values == ["BUY", "SELL"]
    assert by_path["Trade/Side"].nullable is True

    assert by_path["Trade/@currency"].nullable is False


def test_parse_xml_payload() -> None:
    xml_text = """
    <Trade currency="USD">
      <Header>
        <TradeDate>2026-03-15</TradeDate>
      </Header>
      <Notional>500000.1250</Notional>
    </Trade>
    """
    parsed = parse_artifact(raw_text=xml_text, name="trade.xml")
    assert parsed.detected_format == "xml_payload"
    by_path = {f.path: f for f in parsed.fields}

    assert by_path["Trade/@currency"].data_type == "string"
    assert by_path["Trade/Header/TradeDate"].data_type == "date"
    assert by_path["Trade/Notional"].data_type == "decimal"
    assert by_path["Trade/Notional"].scale == 4


def test_parse_sql_ddl_with_decimal_varchar_and_constraints() -> None:
    sql_text = """
    -- FX Trades table v1
    CREATE TABLE fx_trades (
        trade_id VARCHAR(36) NOT NULL PRIMARY KEY,
        fx_rate DECIMAL(18,6) NOT NULL,
        notional NUMERIC(20, 4) NOT NULL,
        trade_ts TIMESTAMP NOT NULL,
        book_code VARCHAR(16) NULL,
        status VARCHAR(12) NOT NULL CHECK (status IN ('NEW', 'FILLED', 'CANCELLED'))
    );
    """
    parsed = parse_artifact(raw_text=sql_text, name="fx_trades.sql")
    assert parsed.detected_format == "sql_ddl"
    by_path = {f.path: f for f in parsed.fields}

    assert by_path["fx_trades.trade_id"].max_length == 36
    assert by_path["fx_trades.trade_id"].nullable is False

    fx_rate = by_path["fx_trades.fx_rate"]
    assert fx_rate.data_type == "decimal"
    assert fx_rate.precision == 18
    assert fx_rate.scale == 6
    assert fx_rate.nullable is False

    assert by_path["fx_trades.trade_ts"].data_type == "datetime"
    assert by_path["fx_trades.book_code"].nullable is True
    assert by_path["fx_trades.status"].enum_values == ["NEW", "FILLED", "CANCELLED"]


def test_parse_fix_tag_value_pipe_and_soh_messages() -> None:
    fix_msg = (
        "8=FIX.4.4|9=145|35=D|49=BUYER|56=BROKER|34=12|55=EUR/USD|"
        "44=1.084525|38=1000000.00|60=20260315-14:30:00.123|15=EUR|9001=FX_DESK|10=128|"
    )
    parsed = parse_artifact(raw_text=fix_msg, name="order.fix")
    assert parsed.detected_format == "fix_tag_value"
    by_path = {f.path: f for f in parsed.fields}

    assert by_path["FIX.35_MsgType"].sample_value == "D"
    assert by_path["FIX.55_Symbol"].sample_value == "EUR/USD"
    assert by_path["FIX.44_Price"].data_type == "decimal"
    assert by_path["FIX.44_Price"].scale == 6
    assert by_path["FIX.38_OrderQty"].data_type == "decimal"
    assert by_path["FIX.38_OrderQty"].scale == 2
    assert by_path["FIX.60_TransactTime"].data_type == "datetime"
    assert by_path["FIX.15_Currency"].sample_value == "EUR"
    assert by_path["FIX.9001_CustomTag9001"].sample_value == "FX_DESK"


def test_parse_csv_infers_types_nullability_and_scale() -> None:
    csv_text = (
        "trade_id,fx_rate,qty,comment\n"
        "T1,1.084525,1000,initial\n"
        "T2,1.0910,2500,\n"
    )
    parsed = parse_artifact(raw_text=csv_text, name="trades.csv")
    assert parsed.detected_format == "csv"
    by_path = {f.path: f for f in parsed.fields}

    assert by_path["trade_id"].nullable is False
    assert by_path["fx_rate"].data_type == "decimal"
    assert by_path["fx_rate"].scale == 6
    assert by_path["qty"].data_type == "integer"
    assert by_path["comment"].nullable is True
