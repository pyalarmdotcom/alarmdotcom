# Legacy MJPEG cameras

[Issue #592](https://github.com/pyalarmdotcom/alarmdotcom/issues/592) reports ADC-V721W cameras whose live-video response advertises `isMjpeg: true` and a signed `proxyUrl`, without usable WebRTC credentials. The reporter supplied a sanitized working patch and playback observations for four cameras.

The integration recognizes this response and relays the stream through Home Assistant's native authenticated camera proxy. Use a native camera card with `camera_view: live`, such as a picture-entity card. The custom Alarm.com WebRTC card remains for WebRTC cameras; an MJPEG marker is never passed to its signaling code. Neither the signed URL nor an account token is added to entity state.

```yaml
type: picture-entity
entity: camera.your_camera
camera_view: live
```

Each viewer obtains a fresh signed URL. The video request uses a separate cookie-free client, no account authentication headers, no environment proxy and no redirects. Only HTTPS on port 443 at `legacyvideostream-na01.devicetask.com/ProxyLiveVideoMobile.ashx` is currently evidenced and allowed. Other regions require verified endpoint evidence before expanding this list. Multipart boundaries and frames are preserved; no transcoding is performed. Closing, cancelling, turning off or unloading releases relay resources; an idle upstream read is bounded by 30 seconds. Turn-off also prevents periodic metadata refresh from re-enabling the entity.

The Alarm.com 5.12 and TELUS Security 5.11.3 Android references both contain dedicated MjpegStream and MjpegVideoStreamRequester implementations. Their mobile proxy path uses a form POST, while the supplied web response provides a signed GET URL. Those authentication protocols are kept separate.

Offline tests cover transport selection, shared authentication recovery, URL validation, credential isolation, multipart forwarding, cancellation and turn-off/unload. A local synthetic HTTP test exercises the real relay. No compatible camera was accessed for this change. The reporter observed playback ending around 182 seconds; the cause and lifetime have not been independently verified. This patch ends the response when the upstream stream ends and does not add automatic reconnection or audio.
