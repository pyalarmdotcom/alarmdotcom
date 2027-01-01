# Alarm.com for Home Assistant

Unofficial community-maintained integration, not affiliated with Alarm.com. Install only one distribution.

HACS default catalog | [Stable release](https://github.com/pyalarmdotcom/alarmdotcom/releases/latest) | [Documentation](https://github.com/pyalarmdotcom/alarmdotcom) | [Report an issue](https://github.com/pyalarmdotcom/alarmdotcom/issues)

## Supported Devices

| Device | Actions |
|--------|---------|
| Alarm Panel | Arm Away, Arm Stay, Arm Night, Disarm |
| Garage Door / Gate | Open, Close |
| Lock | Lock, Unlock |
| Light | On, Off, Brightness |
| Thermostat | Heat, Cool, Auto, Fan, Schedule |
| Water Valve | Open, Close |
| Sensor | Contact, Motion, Smoke, CO, Water, Glass Break, Freeze |
| Camera | WebRTC live stream, Snapshot |

## Camera Setup

After restarting, the integration registers its bundled WebRTC card on storage-managed dashboards. Add to any dashboard:

```yaml
type: custom:alarm-webrtc-card
entity: camera.your_camera_name
```

## Requirements

- Home Assistant 2025.5.0 or newer
- An active Alarm.com account with security system access
