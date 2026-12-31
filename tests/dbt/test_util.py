from __future__ import annotations

import pandas as pd  # noqa: TID253
from sqlmesh.dbt.util import pandas_to_agate


def test_pandas_to_agate_type_coercion():
    df = pd.DataFrame({"data": ["_2024_01_01", "_2024_01_02", "_2024_01_03"]})
    agate_rows = pandas_to_agate(df).rows

    values = [v[0] for v in agate_rows.values()]
    assert values == ["_2024_01_01", "_2024_01_02", "_2024_01_03"]


def test_pandas_to_agate_returns_nulls_as_none():
    df = pd.DataFrame(
        {
            "ts": [pd.Timestamp("2024-01-02"), pd.NaT],
            "value": [1.5, float("nan")],
            "name": ["a", None],
        }
    )
    columns = pandas_to_agate(df).columns

    assert columns["ts"].values() == (pd.Timestamp("2024-01-02"), None)
    assert columns["value"].values() == (1.5, None)
    assert columns["name"].values() == ("a", None)
