"""The data layer's S3 client signs only with its own key (ADR-0021 §2.8)."""

import boto3
import pytest

from shiro_mlops.core.config import Settings
from shiro_mlops.core.data_layer_s3 import MissingDataLayerKeyError, data_layer_s3_client

KEY = {"DATA_AWS_ACCESS_KEY_ID": "AKIADATALAYER", "DATA_AWS_SECRET_ACCESS_KEY": "data-secret"}


def test_the_client_signs_with_the_data_layer_key_in_the_configured_region(mocker) -> None:
    create_client = mocker.patch("boto3.client", wraps=boto3.client)

    client = data_layer_s3_client(Settings(_env_file=None, AWS_DEFAULT_REGION="us-west-2", **KEY))

    assert client.meta.region_name == "us-west-2"
    create_client.assert_called_once_with(
        "s3",
        region_name="us-west-2",
        aws_access_key_id="AKIADATALAYER",
        aws_secret_access_key="data-secret",
        config=None,
    )


@pytest.mark.parametrize(
    ("configured", "missing"),
    [
        ({}, ["DATA_AWS_ACCESS_KEY_ID", "DATA_AWS_SECRET_ACCESS_KEY"]),
        ({"DATA_AWS_ACCESS_KEY_ID": "AKIADATALAYER"}, ["DATA_AWS_SECRET_ACCESS_KEY"]),
        ({"DATA_AWS_SECRET_ACCESS_KEY": "data-secret"}, ["DATA_AWS_ACCESS_KEY_ID"]),
    ],
    ids=["both", "secret", "id"],
)
def test_a_missing_key_is_named_and_no_other_credential_is_used(
    configured: dict[str, str], missing: list[str], monkeypatch: pytest.MonkeyPatch, mocker
) -> None:
    """The forecast view's upload key sits in the same container, where boto3 would find it."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAFORECASTVIEW")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "forecast-view-secret")
    create_client = mocker.patch("boto3.client")
    settings = Settings(_env_file=None, **configured)

    with pytest.raises(MissingDataLayerKeyError) as raised:
        data_layer_s3_client(settings)

    named = [name for name in KEY if name in str(raised.value)]
    assert named == missing
    create_client.assert_not_called()


def test_the_data_layer_secret_never_appears_in_the_settings_repr() -> None:
    assert "data-secret" not in repr(Settings(_env_file=None, **KEY))
