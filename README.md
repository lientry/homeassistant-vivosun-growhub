# Vivosun GrowHub for Home Assistant

Connect GrowHub controllers and supported Vivosun devices from the Vivosun app to Home Assistant.

Requires Home Assistant 2026.11.0 or newer.

Requires your Vivosun app account. Device control and sensor readings use the Vivosun cloud. GrowCam video streams over your local network.

[![GitHub releases](https://img.shields.io/github/v/release/lientry/homeassistant-vivosun-growhub?style=flat-square&label=GitHub%20releases)](https://github.com/lientry/homeassistant-vivosun-growhub/releases)

<!-- ha-marketplace:exclude-start -->
## Quick Start

1. Install **Vivosun GrowHub** through the [Marketplace](https://www.home-assistant.io/integrations/marketplace).
2. Restart Home Assistant.
3. Add **Vivosun GrowHub** and sign in with your Vivosun app account.

[![Install with Marketplace](https://img.shields.io/badge/Install_with-Marketplace-41BDF5?style=for-the-badge)](https://my.home-assistant.io/redirect/hacs_repository/?owner=lientry&repository=homeassistant-vivosun-growhub&category=integration) [![Add Integration](https://img.shields.io/badge/Add-Integration-18BCF2?style=for-the-badge)](https://my.home-assistant.io/redirect/config_flow_start/?domain=vivosun_growhub)
<!-- ha-marketplace:exclude-end -->

## Gardens

Each garden in the Vivosun app appears as a native Home Assistant service device, with its connected physical devices beneath it. Garden sensors show the configured recipe and stage, plus equipment schedules where available, including for gardens without a connected controller.

**Upgrading?** Controller plan sensors now belong to gardens. If automations or dashboards reference the old controller plan sensors, update those references to garden sensors after upgrading. Physical controls keep their entity IDs.

## Supported devices

| Device | Controls | Sensors |
| --- | --- | --- |
| GrowHub E42, E42A | Grow light, circulation and duct fans, saved programs | Probe and built-in temperature, humidity and VPD |
| GrowHub E42A+ | Grow light, circulation and duct fans, saved programs | Probe and built-in climate, probe CO₂ and relative light, configured ports |
| GrowHub E25 | Light and fan controls and saved programs based on USB port configuration | Configured USB port and connection |
| GrowHub X42 | Grow light and fan presets, AI mode and level, day/night targets, lighting settings, paired W70 and H05 controls | Probe and built-in climate, AI VPD targets, paired accessory output and low-water warning |
| GrowHub A10 | One AC outlet with manual on/off | Connection |
| GrowHub A22 | Two USB and two AC outputs with Manual, Cycle and temperature/humidity Auto settings | Probe temperature, humidity and VPD |
| AeroLab THB1 | None | Temperature, humidity, VPD, raw battery reading and Bluetooth signal strength when reported |
| VGrow | Grow light and fan presets, two USB outputs | Temperature, humidity, VPD, DWC water level and temperature |
| VSeed S40 | Growth stage, Quick Irrigation, stage temperature, humidity, light and irrigation settings (mode, start time, runs per day) | Root, heater and dome temperature, dome humidity, VPD, current light intensity, current fan level, heater state, irrigation mode, water pump and Low Water |
| VCure C80 | Built-in programs, privacy glass, interior light and door lock | Inside and outside temperature, humidity and VPD |
| AeroStream H05 | Power, manual/auto mode and target humidity | Probe climate and Low Water instead of water level |
| Other supported AeroStream humidifiers | Power, manual/auto mode and target humidity | Probe climate and water level |
| AeroFlux W70, W72 | Power and target temperature | Probe temperature, humidity and VPD when reported |
| AeroLush C08 | Power, cooling and target temperature | Probe temperature, humidity and VPD |
| AeroDrain dehumidifiers | Power and target humidity | Probe temperature, humidity and VPD |
| GrowCam | Local video stream | None |

Enable spectrum presets and circulation-fan oscillation in integration options for controllers with compatible equipment.

## Support

For problems or a new device, follow the [support capture guide](docs/support-capture-recon-checklist.md) and share the diagnostics in a [GitHub issue](https://github.com/lientry/homeassistant-vivosun-growhub/issues).

## License

[MIT license](LICENSE). Unofficial integration. VIVOSUN trademarks belong to their owners. Vendor names are only used to identify device compatibility.
