from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from homeiot_batch import parquet_writer
from homeiot_batch.config import Config
from homeiot_batch.transform import Row

TARGET_DATE = date(2026, 12, 5)


@pytest.fixture
def config(tmp_path: Path) -> Config:
    config = Config.load()
    config.parquet_base_dir = str(tmp_path)
    return config


def reading(power: float) -> Row:
    timestamp = datetime(2026, 12, 5, 9, tzinfo=timezone.utc)
    jst = timestamp.astimezone(timezone(timedelta(hours=9)))
    return timestamp, jst, "home", power, 5628.73, 0.0, timestamp


def test_replaces_existing_partition_after_validating_new_file(config: Config) -> None:
    partition = parquet_writer.write_parquet_dataset(
        config, TARGET_DATE, [reading(250)]
    )
    updated = parquet_writer.write_parquet_dataset(config, TARGET_DATE, [reading(255)])

    assert updated == partition
    assert pq.ParquetFile(partition / "part-0000.parquet").read()[
        "instant_power_w"
    ].to_pylist() == [255.0]
    assert list(partition.parent.glob(".parquet-*")) == []


@pytest.mark.parametrize("failure", ["write", "invalid_footer", "replace", "empty"])
def test_preserves_existing_partition_when_rebuild_fails(
    config: Config, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    partition = parquet_writer.write_parquet_dataset(
        config, TARGET_DATE, [reading(250)]
    )
    archived = partition / "part-0000.parquet"
    original = archived.read_bytes()

    def fail(*_args: object) -> None:
        raise OSError("simulated disk failure")

    def corrupt(path: Path, *_args: object) -> None:
        path.write_bytes(b"incomplete Parquet data")

    if failure == "write":
        monkeypatch.setattr(parquet_writer, "_write_table", fail)
    elif failure == "invalid_footer":
        monkeypatch.setattr(parquet_writer, "_write_table", corrupt)
    elif failure == "replace":
        monkeypatch.setattr(parquet_writer.os, "replace", fail)

    with pytest.raises((OSError, ValueError)):
        rows = [] if failure == "empty" else [reading(255)]
        parquet_writer.write_parquet_dataset(config, TARGET_DATE, rows)

    assert archived.read_bytes() == original
    assert list(partition.parent.glob(".parquet-*")) == []


def test_failed_first_publish_exposes_no_partition(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_args: object) -> None:
        raise OSError("simulated publish failure")

    monkeypatch.setattr(parquet_writer.os, "replace", fail)
    with pytest.raises(OSError, match="simulated publish failure"):
        parquet_writer.write_parquet_dataset(config, TARGET_DATE, [reading(250)])

    assert list((Path(config.parquet_base_dir) / "raw_meter_readings").iterdir()) == []
