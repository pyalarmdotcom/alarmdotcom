"""Issue 190: mobile GetLiveVideoStream fallback for SkyBell live view."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.alarmdotcom.camera import AlarmDotComCamera
from custom_components.alarmdotcom.camera_api import AlarmCameraSession, summarize_website_stream
from custom_components.alarmdotcom.const import is_vdb105_camera
from custom_components.alarmdotcom.mobile_video import (
    MobileVideoClient,
    _trusted_sso_url,
    first_playable_endpoint,
    first_webrtc_endpoint,
    mobile_device_id,
    parse_live_video_stream,
    parse_login_response,
    summarize_live_video_stream,
    webrtc_config_from_mobile,
)

SRTP_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
SRTP_XML = f"""
<lvsr ts="0" Resolution="640x480" StreamId="1">
  <vsel>
    <vsei st="1">
      <srtp vip="203.0.113.9" vp="5004" vck="{SRTP_KEY}"
            aip="203.0.113.9" ap="5006" ack="{SRTP_KEY}" sdp=""/>
    </vsei>
  </vsel>
</lvsr>
"""

RTSP_XML = """
<lvsr ts="0">
  <vsel>
    <vsei st="0">
      <rtsp rtspurl="rtsp://cam.example/live" csda="false" bfmrs="200"/>
    </vsei>
  </vsel>
</lvsr>
"""

WEBRTC_XML = """
<lvsr TokenStatus="0">
  <vsel>
    <vsei st="3">
      <webrtc SignalingServerUrl="wss://sig.example/ws"
              SignalingServerToken="sig-token"
              CameraAuthToken="cam-token"/>
    </vsei>
  </vsel>
</lvsr>
"""


def test_mobile_device_id_uses_website_camera_prefix():
    """Website camera IDs carry the APK DeviceId before the channel suffix."""
    assert mobile_device_id("108372547-2048") == 108372547
    assert mobile_device_id("system-2048") is None


def test_srtp_reply_is_summarized_and_not_played():
    """An SRTP mobile reply is logged by type and is not treated as WebRTC."""
    parsed = parse_live_video_stream(SRTP_XML)
    summary = summarize_live_video_stream(parsed)
    assert first_webrtc_endpoint(parsed) is None
    assert summary["ok"] is True
    assert summary["endpoints"] == [
        {"type": "srtp", "st": 1, "has_video_host": True, "has_video_key": True, "video_port": 5004}
    ]
    assert SRTP_KEY not in str(summary)
    assert "203.0.113.9" not in str(summary)


def test_parse_success_follows_apk_live_video_flags():
    """Live-video playback follows the APK he/s/ts success markers."""
    missing_ts = parse_live_video_stream(
        '<lvsr s="true"><vsel><vsei st="3"><webrtc SignalingServerUrl="wss://sig.example/ws" '
        'SignalingServerToken="sig-token" CameraAuthToken="cam-token"/></vsei></vsel></lvsr>'
    )
    error = parse_live_video_stream(
        '<lvsr ts="0" he="true"><vsel><vsei st="3"><webrtc SignalingServerUrl="wss://sig.example/ws" '
        'SignalingServerToken="sig-token" CameraAuthToken="cam-token"/></vsei></vsel></lvsr>'
    )
    assert first_webrtc_endpoint(missing_ts)["type"] == "webrtc"
    assert first_webrtc_endpoint(error) is None


def test_login_response_requires_apk_success_result():
    """Mobile login follows the APK login-result and client-version checks."""
    parsed = parse_login_response('<lalr st="SESSION" slt="SLT" dcid="123" lr="2" cvs="0"/>')
    assert parsed["session_token"] == "SESSION"
    assert parsed["customer_id"] == 123
    try:
        parse_login_response('<lalr st="SESSION" lr="1" cvs="0"/>')
    except ValueError:
        pass
    else:
        raise AssertionError("rejected login result was accepted")


def test_rtsp_reply_is_summarized_and_webrtc_maps_to_card_fields():
    """RTSP stays diagnostic-only, and WebRTC maps onto the existing card fields."""
    rtsp = parse_live_video_stream(RTSP_XML)
    webrtc = first_webrtc_endpoint(parse_live_video_stream(WEBRTC_XML))
    summary = summarize_live_video_stream(rtsp)
    assert first_webrtc_endpoint(rtsp) is None
    assert summary["endpoints"] == [{"type": "rtsp", "st": 0, "has_rtsp_url": True}]
    assert "rtsp://cam.example/live" not in str(summary)
    config = webrtc_config_from_mobile(webrtc)
    assert config["streamType"] == "endToEnd"
    assert config["signallingServerUrl"] == "wss://sig.example/ws"
    assert config["cameraAuthToken"] == "cam-token"


def test_website_stream_summary_omits_credentials():
    """Website stream logging keeps transport facts and drops credentials."""
    summary = summarize_website_stream(
        {
            "data": {
                "attributes": {
                    "isMjpeg": False,
                    "janusGatewayUrl": "wss://example.test/janus",
                    "janusToken": "secret-janus",
                    "errorEnum": 0,
                }
            },
            "included": [{"type": "video/videoSources/endToEndWebrtcConnectionInfo", "attributes": {}}],
        }
    )
    assert summary["has_janus_gateway"] is True
    assert summary["has_janus_token"] is True
    assert "secret-janus" not in str(summary)
    assert "wss://example.test/janus" not in str(summary)


@pytest.mark.asyncio
async def test_empty_web_stream_uses_mobile_webrtc_source():
    """An empty website stream document falls back to a mobile WebRTC source."""
    session = AlarmCameraSession("test-user", session=MagicMock())
    response = MagicMock()
    response.json = AsyncMock(return_value={"data": {"attributes": {}}, "included": []})
    session.get = AsyncMock(return_value=response)
    session.get_mobile_stream_info = AsyncMock(
        return_value={
            "streamType": "endToEnd",
            "signallingServerUrl": "wss://sig.example/ws",
            "signallingServerToken": "sig-token",
            "cameraAuthToken": "cam-token",
        }
    )
    assert await session.get_stream_info("108372547-2048") is None
    session.get_mobile_stream_info.assert_not_called()
    config = await session.get_stream_info("108372547-2048", allow_mobile=True)
    assert config["streamType"] == "endToEnd"
    session.get_mobile_stream_info.assert_awaited_once()


@pytest.mark.asyncio
async def test_web_janus_stream_does_not_call_mobile():
    """A working website Janus document stays on the existing web path."""
    session = AlarmCameraSession("test-user", session=MagicMock())
    response = MagicMock()
    response.json = AsyncMock(
        return_value={
            "data": {
                "attributes": {
                    "janusGatewayUrl": "wss://example.test/janus",
                    "janusToken": "synthetic",
                }
            },
            "included": [],
        }
    )
    session.get = AsyncMock(return_value=response)
    session.get_mobile_stream_info = AsyncMock(return_value={"streamType": "endToEnd"})
    config = await session.get_stream_info("108372547-2048")
    assert config["streamType"] == "janus"
    session.get_mobile_stream_info.assert_not_called()


def test_sso_handoff_host_validation():
    """Reject non-HTTPS, userinfo, host suffix, and alternate port handoffs."""
    assert _trusted_sso_url("https://www.alarm.com/login?LoginAsKey=secret")
    for url in (
        "http://www.alarm.com/login?LoginAsKey=secret",
        "https://www.alarm.com.evil.test/login?LoginAsKey=secret",
        "https://www.alarm.com@evil.test/login?LoginAsKey=secret",
        "https://www.alarm.com:8443/login?LoginAsKey=secret",
        "javascript:alert(1)",
    ):
        assert not _trusted_sso_url(url)


@pytest.mark.asyncio
async def test_sso_rejection_does_not_retry_password_or_login():
    """A rejected SSO handoff never triggers credential login."""
    camera = MagicMock()
    client = MobileVideoClient(camera)
    client._sso_login_as_token = AsyncMock(side_effect=ValueError("rejected"))
    with pytest.raises(ValueError, match="rejected"):
        await client.ensure_login()
    with pytest.raises(RuntimeError, match="cooling down"):
        await client.ensure_login()
    client._sso_login_as_token.assert_awaited_once()
    camera.session.post.assert_not_called()


@pytest.mark.asyncio
async def test_repeated_empty_mobile_stream_cools_down():
    """An offline camera does not repeat mobile requests immediately."""
    session = AlarmCameraSession("test-user", session=MagicMock())
    client = MagicMock()
    client.get_live_video_stream = AsyncMock(return_value={"ok": True, "endpoints": []})
    session._mobile_client = client
    assert await session.get_mobile_stream_info("108372547-2048") is None
    assert await session.get_mobile_stream_info("108372547-2048") is None
    client.get_live_video_stream.assert_awaited_once()


@pytest.mark.asyncio
async def test_sso_rejects_external_redirect_even_with_token():
    """Untrusted handoffs cannot supply login-as tokens."""
    camera = MagicMock()
    response = MagicMock(status=302, url="https://mobile.alarm.com/MobileServlet/SSO/SSORedirectHandler.ashx")
    response.headers = {"Location": "https://evil.test/?LoginAsKey=stolen"}
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=None)
    camera.session.get.return_value = context
    client = MobileVideoClient(camera)
    client._promote_website_cookies = MagicMock()
    with pytest.raises(ValueError, match="untrusted"):
        await client._sso_login_as_token()
    camera.session.get.assert_called_once()


@pytest.mark.asyncio
async def test_mobile_credential_post_does_not_follow_redirect():
    """Credential posts must reject redirects without following them."""
    camera = MagicMock()
    response = MagicMock(status=302)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=None)
    camera.session.post.return_value = context
    client = MobileVideoClient(camera)
    client._promote_website_cookies = MagicMock()
    with pytest.raises(ValueError, match="redirected"):
        await client._post({"Action": "LoginAsLogin", "LoginAsLoginToken": "secret"})
    assert camera.session.post.call_args.kwargs["allow_redirects"] is False


def test_only_adc_vdb105_is_mobile_eligible():
    """Similar doorbells and unknown models cannot enter the mobile path."""
    assert is_vdb105_camera({"deviceModel": "ADC-VDB105"})
    for model in ("ADC-VDB105x", "VDB105", "ADC-VDB106", "ADC-VDB105-extra", ""):
        assert not is_vdb105_camera({"deviceModel": model})


@pytest.mark.asyncio
async def test_unsupported_website_result_marks_opt_in_without_mobile_login():
    """Only a successful but unsupported website response suggests opt-in."""
    session = AlarmCameraSession("test-user", session=MagicMock())
    response = MagicMock()
    response.json = AsyncMock(return_value={"data": {"attributes": {"errorEnum": 0}}, "included": []})
    session.get = AsyncMock(return_value=response)
    session.get_mobile_stream_info = AsyncMock()
    assert await session.get_stream_info("108372547-2048") is None
    assert session.stream_failures["108372547-2048"] == "mobile_opt_in_available"
    session.get_mobile_stream_info.assert_not_called()
    response.json = AsyncMock(return_value={"data": {"attributes": {"errorEnum": 2}}, "included": []})
    assert await session.get_stream_info("108372547-2048") is None
    assert session.stream_failures["108372547-2048"] == "device_not_connected"


@pytest.mark.asyncio
async def test_other_model_never_allows_mobile_even_if_selected():
    """Forged options cannot route a non-VDB105 viewer into mobile SSO."""
    session = MagicMock()
    session.get_stream_info = AsyncMock(return_value=None)
    camera = AlarmDotComCamera(
        session, {"id": "other-1", "deviceModel": "ADC-VDB106"},
        "entry-id", timedelta(minutes=30), mobile_live_view=True,
    )
    camera.async_write_ha_state = MagicMock()
    await camera._fetch_stream_info(viewer=True)
    assert session.get_stream_info.await_args.kwargs["allow_mobile"] is False


@pytest.mark.asyncio
async def test_selected_vdb105_mobile_only_on_viewer_request():
    """Even opted-in doorbells never log in on periodic or setup fetches."""
    session = MagicMock()
    session.get_stream_info = AsyncMock(return_value=None)
    camera = AlarmDotComCamera(
        session, {"id": "vdb-1", "deviceModel": "ADC-VDB105"},
        "entry-id", timedelta(minutes=30), mobile_live_view=True,
    )
    camera.async_write_ha_state = MagicMock()
    await camera._fetch_stream_info()
    await camera._fetch_stream_info(viewer=True)
    assert [call.kwargs["allow_mobile"] for call in session.get_stream_info.await_args_list] == [False, True]


def test_webrtc_selected_even_after_srtp() -> None:
    """Skip unsupported SRTP and use the complete WebRTC endpoint."""
    parsed = parse_live_video_stream(
        '<lvsr ts="0" s="true" he="false"><vsel>'
        '<vsei st="1"><srtp vip="1.2.3.4" vp="5004" '
        'vck="dmlkZW9rZXkwMTIzNDU2Nzg5"/></vsei>'
        '<vsei st="3"><webrtc SignalingServerUrl="wss://x" '
        'SignalingServerToken="t" CameraAuthToken="c"/></vsei>'
        "</vsel></lvsr>"
    )
    assert first_webrtc_endpoint(parsed)["type"] == "webrtc"


@pytest.mark.asyncio
async def test_offline_camera_skips_mobile_login():
    """An explicit offline response should never create a second session."""
    session = AlarmCameraSession("test-user", session=MagicMock())
    response = MagicMock()
    response.json = AsyncMock(return_value={"data": {"attributes": {"errorEnum": 2}}})
    session.get = AsyncMock(return_value=response)
    session.get_mobile_stream_info = AsyncMock()
    assert await session.get_stream_info("108372547-2048", allow_mobile=True) is None
    session.get_mobile_stream_info.assert_not_called()

def test_native_endpoint_prefers_valid_srtp_in_provider_order():
    """Preserve native endpoint order without accepting malformed SRTP keys."""
    parsed = parse_live_video_stream(SRTP_XML)
    assert first_playable_endpoint(parsed)["type"] == "srtp"
    assert first_playable_endpoint(parse_live_video_stream(RTSP_XML))["type"] == "rtsp"
    parsed["endpoints"][0]["vck"] = "invalid"
    assert first_playable_endpoint(parsed) is None


@pytest.mark.asyncio
async def test_native_stream_source_only_for_selected_doorbell():
    """Standard HA live view can request the private source only when opted in."""
    session = MagicMock()
    session.get_native_stream_url.return_value = None
    async def fetch(*args, **kwargs):
        session.get_native_stream_url.return_value = "http://127.0.0.1:54321/private"
        return {"streamType": "nativeH264"}

    session.get_stream_info = AsyncMock(side_effect=fetch)
    info = {"id": "vdb-1", "deviceModel": "ADC-VDB105"}
    camera = AlarmDotComCamera(session, info, "entry", timedelta(minutes=30), mobile_live_view=True)
    camera.async_write_ha_state = MagicMock()
    assert await camera.stream_source() == "http://127.0.0.1:54321/private"
    assert session.get_stream_info.await_args.kwargs["allow_native"] is True
    assert camera._webrtc_config is None
    excluded = AlarmDotComCamera(session, info, "entry", timedelta(minutes=30))
    assert await excluded.stream_source() is None
