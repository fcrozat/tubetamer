"""Regression tests for resolving legacy channel display names."""

import asyncio

import youtube.extractor as extractor


def test_display_name_fallback_avoids_invalid_handle_request(monkeypatch):
    monkeypatch.setattr(extractor, "_resolve_channel_id", lambda name: "UC123")

    async def resolve_handle(channel_id):
        assert channel_id == "UC123"
        return "@arnaudfilleul"

    monkeypatch.setattr(
        extractor, "resolve_handle_from_channel_id", resolve_handle
    )

    def unexpected_direct_request(*args, **kwargs):
        raise AssertionError("invalid display-name handle reached YoutubeDL")

    monkeypatch.setattr(extractor.yt_dlp, "YoutubeDL", unexpected_direct_request)

    result = asyncio.run(
        extractor.resolve_channel_handle("@La chaîne naturaliste")
    )

    assert result == {
        "channel_name": "La chaîne naturaliste",
        "channel_id": "UC123",
        "handle": "@arnaudfilleul",
    }
