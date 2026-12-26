"""Gate for the optional ``aws`` extra (boto3/botocore).

The real-AWS passthrough features (``type: aws-gateway`` targets,
``lambda.backend: aws`` and SigV4 outbound auth) need boto3, which is
deliberately NOT a base dependency -- the core gateway stays AWS-SDK-free.
Import through here so a missing extra surfaces as a config-time error with the fix in the message.
"""

from __future__ import annotations

from typing import Any


def require_boto3() -> Any:
    """Import and return boto3, or raise with the install hint."""
    try:
        import boto3
    except ImportError as exc:
        raise ValueError("this target/backend requires the aws extra: pip install 'localcore-gateway[aws]'") from exc
    return boto3


def aws_session(profile: str | None, region: str | None) -> Any:
    """A boto3 session; an unknown profile or a broken AWS config is a config error."""
    boto3 = require_boto3()
    from botocore.exceptions import BotoCoreError

    try:
        return boto3.Session(profile_name=profile, region_name=region)
    except BotoCoreError as exc:
        raise ValueError(str(exc)) from exc
