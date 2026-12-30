"""Config flow to configure Alarmdotcom."""

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal

import _pyalarmdotcomajax as pyadc
import aiohttp
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_ACTIVITY_POLL_INTERVAL,
    CONF_ARM_AWAY,
    CONF_ARM_CODE,
    CONF_ARM_HOME,
    CONF_ARM_MODE_OPTIONS,
    CONF_ARM_NIGHT,
    CONF_CAMERA_MOBILE_LIVE_VIEW,
    CONF_CAMERA_ON_DEMAND,
    CONF_CAMERA_STREAM_TRANSPORT,
    CONF_CAMERA_TOKEN_REFRESH_INTERVAL,
    CONF_FULL_STATE_POLL_INTERVAL,
    CONF_IGNORE_MIXED_ANALYTICS,
    CONF_MFA_TOKEN,
    CONF_OPTIONS_DEFAULT,
    CONF_OTP,
    CONF_OTP_METHOD,
    CONF_OTP_METHODS_LIST,
    CONF_PROVIDER,
    CONF_REMOVE_ARM_CODE,
    DOMAIN,
    PROVIDER_ALARMCOM,
    PROVIDER_TELUS,
    is_vdb105_camera,
)
from .schema import vol

LOGGER = logging.getLogger(__name__)
SETUP_STAGE_TIMEOUT_S = 240
LegacyArmingOptions = Literal["home", "away", "true", "false"]


class ADCFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle an Alarmdotcom config flow."""

    # Match the final schema produced by async_migrate_entry.
    VERSION = 5

    def __init__(self) -> None:
        """Initialize the Alarmdotcom flow."""
        self.config: dict[str, Any] = {}
        self.system_id: str | None = None
        self.sensor_data: dict[str, Any] | None = None
        self._config_title: str | None = None
        self.bridge: pyadc.AlarmBridge | None = None
        self._existing_entry: config_entries.ConfigEntry | None = None
        self._otp_options: pyadc.OtpRequired | None = None
        self.otp_method: pyadc.OtpType | None = None

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> "ADCOptionsFlowHandler":
        """Tell Home Assistant that this integration supports configuration options."""
        return ADCOptionsFlowHandler(config_entry)

    @asynccontextmanager
    async def _setup_stage(self, stage: str) -> AsyncIterator[None]:
        """Log bounded setup steps using safe fields."""
        started = time.monotonic()
        LOGGER.info("Alarm.com setup [%s]: %s started.", self.flow_id, stage)
        try:
            async with asyncio.timeout(SETUP_STAGE_TIMEOUT_S):
                yield
        except (pyadc.OtpRequired, pyadc.MustConfigureMfa) as err:
            LOGGER.info(
                "Alarm.com setup [%s]: %s needs two-factor authentication after %.1fs (%s).",
                self.flow_id, stage, time.monotonic() - started, type(err).__name__,
            )
            raise
        except Exception as err:
            detail = ""
            if stage == "sign-in" and self.bridge is not None:
                auth = self.bridge.auth_controller
                detail = f" during {auth.login_step}"
                if timings := auth.login_step_timings():
                    detail += f" [{timings}]"
            error_type = type(err).__name__
            if isinstance(err, (pyadc.ServiceUnavailable, pyadc.UnexpectedResponse)) and err.__cause__:
                cause = err.__cause__
                error_type += f"; cause={type(cause).__name__}"
                if isinstance(cause, aiohttp.ClientResponseError):
                    error_type += f"; HTTP {cause.status}"
            LOGGER.warning(
                "Alarm.com setup [%s]: %s failed%s after %.1fs (%s).",
                self.flow_id, stage, detail, time.monotonic() - started, error_type,
            )
            raise
        else:
            LOGGER.info(
                "Alarm.com setup [%s]: %s completed in %.1fs.",
                self.flow_id, stage, time.monotonic() - started,
            )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None, *, setup_error: str | None = None
    ) -> ConfigFlowResult:
        """Gather configuration data when flow is initiated via the user interface."""
        errors = {"base": setup_error} if setup_error else {}

        if user_input is not None:
            self.config = {
                CONF_USERNAME: user_input[CONF_USERNAME],
                CONF_PASSWORD: user_input[CONF_PASSWORD],
                CONF_MFA_TOKEN: user_input.get(CONF_MFA_TOKEN),
            }

            provider = (
                self._existing_entry.data.get(CONF_PROVIDER, PROVIDER_ALARMCOM)
                if self._existing_entry
                else user_input.get(CONF_PROVIDER, PROVIDER_ALARMCOM)
            )
            if provider == PROVIDER_TELUS:
                self.config[CONF_PROVIDER] = PROVIDER_TELUS

            LOGGER.debug("Logging in to provider %s", provider)

            self.bridge = pyadc.AlarmBridge(
                username=self.config[CONF_USERNAME],
                password=self.config[CONF_PASSWORD],
                mfa_token=self.config[CONF_MFA_TOKEN],
                session_factory=lambda: async_create_clientsession(self.hass, connector_owner=False),
                telus=provider == PROVIDER_TELUS,
            )

            try:
                async with self._setup_stage("sign-in"):
                    await self.bridge.login()
            except pyadc.OtpRequired as exc:
                LOGGER.debug("OTP code required. Moving to selection step.")
                self._otp_options = exc
                return await self.async_step_otp_select_method()
            except pyadc.MustConfigureMfa:
                return self.async_abort(reason="must_enable_2fa")
            except (TimeoutError, aiohttp.ClientError, pyadc.ServiceUnavailable, pyadc.UnexpectedResponse, pyadc.NotAuthorized):
                errors["base"] = "cannot_connect"
            except pyadc.AuthenticationFailed:
                errors["base"] = "telus_invalid_auth" if provider == PROVIDER_TELUS else "invalid_auth"
            except Exception:
                errors["base"] = "unknown"
            else:
                return await self.async_step_final()

        creds_schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME): TextSelector(
                    TextSelectorConfig(
                        type=TextSelectorType.TEXT,
                        autocomplete="username",
                    )
                ),
                vol.Required(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(
                        type=TextSelectorType.PASSWORD,
                        autocomplete="current-password",
                    )
                ),
            }
        )

        if self._existing_entry is None:
            creds_schema = creds_schema.extend({
                vol.Optional(CONF_PROVIDER, default=PROVIDER_ALARMCOM): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=PROVIDER_ALARMCOM, label="Alarm.com"),
                            SelectOptionDict(value=PROVIDER_TELUS, label="TELUS SmartHome Security"),
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            })

        return self.async_show_form(
            step_id="user",
            data_schema=creds_schema,
            errors=errors,
            last_step=False,
        )

    async def async_step_otp_select_method(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select OTP method when integration configured through UI."""
        # self.bridge is always set by this point: this step is only ever
        # reached via async_step_user's own successful bridge creation, never
        # invoked independently.
        assert self.bridge is not None
        if not self._otp_options:
            return self.async_abort(reason="no_otp_options")

        enabled_methods = self._otp_options.enabled_2fa_methods
        if not enabled_methods:
            return self.async_abort(reason="no_otp_options")

        errors: dict[str, str] = {}

        # Sensible auto skip:
        # if authenticator app is the ONLY method, nothing needs to be sent.
        # For SMS or email, always show the selector so request_otp() is triggered.
        if (
            user_input is None
            and len(enabled_methods) == 1
            and enabled_methods[0] == pyadc.OtpType.app
        ):
            self.otp_method = enabled_methods[0]
            LOGGER.debug(
                "Only authenticator app is enabled. Skipping method selection."
            )
            return await self.async_step_otp_submit()

        if user_input is not None:
            selected_name = user_input[CONF_OTP_METHOD]
            self.otp_method = next((method for method in enabled_methods if method.name == selected_name), None)

            if self.otp_method is None:
                errors["base"] = "invalid_otp_method"
            else:
                try:
                    if self.otp_method in (pyadc.OtpType.email, pyadc.OtpType.sms):
                        async with self._setup_stage("verification code request"):
                            await self.bridge.auth_controller.request_otp(self.otp_method)

                    return await self.async_step_otp_submit()

                except (
                    TimeoutError,
                    aiohttp.ClientError,
                    pyadc.ServiceUnavailable,
                    pyadc.UnexpectedResponse,
                    pyadc.NotAuthorized,
                ):
                    errors["base"] = "cannot_connect"
                except Exception:
                    errors["base"] = "unknown"

        otp_method_schema = vol.Schema(
            {
                vol.Required(
                    CONF_OTP_METHOD,
                    default=enabled_methods[0].name if enabled_methods else None,
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[m.name for m in enabled_methods],
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key=CONF_OTP_METHODS_LIST,
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="otp_select_method",
            data_schema=otp_method_schema,
            errors=errors,
            last_step=False,
        )

    async def async_step_otp_app_submit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Process a code generated by an authenticator app."""
        return await self.async_step_otp_submit(user_input)

    async def async_step_otp_submit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Gather OTP when integration configured through UI."""
        # self.bridge is always set by this point - see async_step_otp_select_method.
        assert self.bridge is not None
        errors: dict[str, str] = {}
        resend_status = ""
        can_resend = self.otp_method in (pyadc.OtpType.sms, pyadc.OtpType.email)

        if user_input is not None:
            if self.otp_method is None:
                return self.async_abort(reason="otp_method_lost")

            try:
                # Resending is explicit and never submits a blank or old code.
                # Authenticator apps generate their codes locally.
                if can_resend and user_input.get("resend_code", False):
                    async with self._setup_stage("verification code resend"):
                        await self.bridge.auth_controller.request_otp(self.otp_method)
                    resend_status = "A new code was requested. Enter the code when it arrives."
                elif code := (user_input.get(CONF_OTP) or "").strip():
                    async with self._setup_stage("verification code validation"):
                        mfa_cookie = await self.bridge.auth_controller.submit_otp(
                            method=self.otp_method,
                            code=code,
                            device_name=f"Home Assistant {self.hass.config.location_name}",
                        )
                    if mfa_cookie:
                        self.config[CONF_MFA_TOKEN] = mfa_cookie
                        return await self.async_step_final()
                    errors["base"] = "invalid_otp"
                else:
                    errors["base"] = "invalid_otp"
            except pyadc.AuthenticationFailed:
                errors["base"] = "invalid_otp"
            except (
                TimeoutError,
                aiohttp.ClientError,
                pyadc.ServiceUnavailable,
                pyadc.UnexpectedResponse,
                pyadc.NotAuthorized,
            ):
                LOGGER.debug("OTP request or submission failed.")
                errors["base"] = "cannot_connect"
            except Exception:
                LOGGER.debug("Unexpected OTP request or submission failure.")
                errors["base"] = "unknown"

        # SMS/email users can submit the resend control without entering a code.
        code_key = vol.Optional(CONF_OTP) if can_resend else vol.Required(CONF_OTP)
        fields: dict[Any, TextSelector | selector.BooleanSelector] = {
            code_key: TextSelector(
                TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="one-time-code")
            ),
        }
        if can_resend:
            fields[vol.Optional("resend_code", default=False)] = selector.BooleanSelector()
        creds_schema = vol.Schema(fields)

        if self.otp_method == pyadc.OtpType.app:
            return self.async_show_form(
                step_id="otp_app_submit",
                data_schema=creds_schema,
                errors=errors,
                last_step=True,
            )

        return self.async_show_form(
            step_id="otp_submit",
            description_placeholders={"resend_status": resend_status},
            data_schema=creds_schema,
            errors=errors,
            last_step=True,
        )

    async def async_step_final(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create configuration entry using entered data."""
        # self.bridge is always set by this point - see async_step_otp_select_method.
        assert self.bridge is not None
        try:
            async with self._setup_stage("active system lookup"):
                system = await self.bridge.fetch_active_system()
                system_id = str(system.id)
        except (
            TimeoutError,
            aiohttp.ClientError,
            pyadc.UnexpectedResponse,
            pyadc.ServiceUnavailable,
            pyadc.AuthenticationException,
        ):
            return await self.async_step_user(setup_error="cannot_connect")
        except Exception:
            return await self.async_step_user(setup_error="unknown")

        if self._existing_entry and self._existing_entry.unique_id not in (None, system_id):
            return self.async_abort(reason="wrong_account")
        await self.async_set_unique_id(system_id)

        self._config_title = (
            f"{system.name} "
            f"({self.bridge.auth_controller.user_email})"
        )

        if self._existing_entry:
            # Deliberately async_update_and_abort, not the older, separate
            # async_update_entry() + async_reload() pair this used to be:
            # combining an explicit reload with the config-entry update
            # listener already registered in hub.py (which itself reloads
            # in response to ANY entry update, not just options) is exactly
            # the double-reload/race-condition pattern Home Assistant
            # deprecated in 2026.6 (hard error from 2026.12). Verified
            # directly against home-assistant/core's 2026.7.1 source:
            # async_update_and_abort has no reload of its own - it updates
            # the entry (firing the listener, which does the one necessary
            # reload) and aborts, with reason correctly defaulting to
            # "reauth_successful" for this flow source.
            return self.async_update_and_abort(
                self._existing_entry,
                data=self.config,
            )

        # Only enforced for a brand-new entry, not reauth: during reauth the
        # unique_id is expected to match the entry currently being
        # reauthenticated (handled above), so aborting here would incorrectly
        # block a legitimate reauth.
        self._abort_if_unique_id_configured()

        LOGGER.info("Alarm.com setup [%s]: active system found, creating configuration entry.", self.flow_id)
        return self.async_create_entry(
            title=self._config_title,
            data=self.config,
            options=CONF_OPTIONS_DEFAULT,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Refresh credentials in place using the entry's current provider."""
        self._existing_entry = self._get_reconfigure_entry()
        return await self.async_step_user(user_input)

    async def async_step_reauth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Perform reauth upon an API authentication error."""
        self._existing_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_reauth_confirm(user_input)

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Dialog that informs the user that reauth is required."""
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=vol.Schema({}),
            )
        return await self.async_step_user()


class ADCOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle option configuration via Integrations page."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        self.options = dict(config_entry.options)
        self._camera_entry = config_entry
        self._eligible_mobile_cameras: dict[str, str] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """First screen for configuration options. Sets arming code."""
        if user_input is not None:
            if user_input[CONF_REMOVE_ARM_CODE]:
                user_input[CONF_ARM_CODE] = ""
            self.options.update(user_input)
            self.options.pop(CONF_REMOVE_ARM_CODE, None)
            return await self.async_step_modes()

        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_ARM_CODE,
                    default=self.options.get(CONF_ARM_CODE, ""),
                ): selector.selector({"text": {"type": "password"}}),
                vol.Optional(
                    CONF_REMOVE_ARM_CODE,
                    default=False,
                ): selector.selector({"boolean": {}}),
            }
        )

        return self.async_show_form(step_id="init", data_schema=schema)

    async def async_step_modes(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set arming mode profiles."""
        if user_input is not None:
            self.options.update(user_input)
            return await self.async_step_polling()

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_ARM_HOME,
                    default=self.options.get(
                        CONF_ARM_HOME,
                        CONF_OPTIONS_DEFAULT[CONF_ARM_HOME],
                    ),
                ): cv.multi_select(CONF_ARM_MODE_OPTIONS),
                vol.Required(
                    CONF_ARM_AWAY,
                    default=self.options.get(
                        CONF_ARM_AWAY,
                        CONF_OPTIONS_DEFAULT[CONF_ARM_AWAY],
                    ),
                ): cv.multi_select(CONF_ARM_MODE_OPTIONS),
                vol.Required(
                    CONF_ARM_NIGHT,
                    default=self.options.get(
                        CONF_ARM_NIGHT,
                        CONF_OPTIONS_DEFAULT[CONF_ARM_NIGHT],
                    ),
                ): cv.multi_select(CONF_ARM_MODE_OPTIONS),
            }
        )

        return self.async_show_form(
            step_id="modes",
            data_schema=schema,
        )

    async def async_step_polling(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """
        Configure how often this integration polls Alarm.com.

        Both intervals are user-configurable rather than fixed constants,
        specifically so either can be dialed back by anyone who runs into
        a real problem, without needing a code change. The activity poll
        (lock unlock attribution, the general activity feed) hits an
        entirely undocumented Alarm.com endpoint with no confirmed rate
        limit - the default of 15 seconds is a deliberate tradeoff, not a
        guarantee it's always safe to leave that low.
        """
        session = getattr(getattr(self._camera_entry, "runtime_data", None), "camera_session", None)
        if session is not None:
            try:
                cameras = await session.get_camera_list()
            except Exception:
                cameras = []
            self._eligible_mobile_cameras = {
                str(camera["id"]): f'{camera.get("description") or camera["id"]} ({camera["id"]})'
                for camera in cameras
                if is_vdb105_camera(camera) and camera.get("id") is not None
            }
        errors = {}
        if user_input is not None:
            chosen = user_input.get(CONF_CAMERA_MOBILE_LIVE_VIEW)
            if chosen is not None and (
                not isinstance(chosen, list)
                or not set(chosen) <= self._eligible_mobile_cameras.keys()
            ):
                errors["base"] = "invalid_mobile_camera"
            else:
                self.options.update(user_input)
                return self.async_create_entry(title="", data=self.options)

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_ACTIVITY_POLL_INTERVAL,
                    default=self.options.get(
                        CONF_ACTIVITY_POLL_INTERVAL,
                        CONF_OPTIONS_DEFAULT[CONF_ACTIVITY_POLL_INTERVAL],
                    ),
                ): selector.selector(
                    {"number": {"min": 15, "max": 300, "step": 1, "unit_of_measurement": "seconds"}}
                ),
                vol.Required(
                    CONF_FULL_STATE_POLL_INTERVAL,
                    default=self.options.get(
                        CONF_FULL_STATE_POLL_INTERVAL,
                        CONF_OPTIONS_DEFAULT[CONF_FULL_STATE_POLL_INTERVAL],
                    ),
                ): selector.selector(
                    {"number": {"min": 1, "max": 60, "step": 1, "unit_of_measurement": "minutes"}}
                ),
                vol.Optional(
                    CONF_CAMERA_ON_DEMAND,
                    default=self.options.get(CONF_CAMERA_ON_DEMAND, False),
                ): selector.selector({"boolean": {}}),
                vol.Optional(
                    CONF_IGNORE_MIXED_ANALYTICS,
                    default=self.options.get(CONF_IGNORE_MIXED_ANALYTICS, False),
                ): selector.selector({"boolean": {}}),
                vol.Optional(
                    CONF_CAMERA_STREAM_TRANSPORT,
                    default=self.options.get(
                        CONF_CAMERA_STREAM_TRANSPORT,
                        CONF_OPTIONS_DEFAULT[CONF_CAMERA_STREAM_TRANSPORT],
                    ),
                ): selector.selector({"select": {"options": [
                    {"value": "endToEnd", "label": "End-to-end (default)"},
                    {"value": "janus", "label": "Janus proxy"},
                ]}}),
                vol.Required(
                    CONF_CAMERA_TOKEN_REFRESH_INTERVAL,
                    default=self.options.get(
                        CONF_CAMERA_TOKEN_REFRESH_INTERVAL,
                        CONF_OPTIONS_DEFAULT[CONF_CAMERA_TOKEN_REFRESH_INTERVAL],
                    ),
                ): selector.selector(
                    {"number": {"min": 5, "max": 120, "step": 1, "unit_of_measurement": "minutes"}}
                ),
            }
        )

        if self._eligible_mobile_cameras:
            selected = self.options.get(CONF_CAMERA_MOBILE_LIVE_VIEW, [])
            if not isinstance(selected, list):
                selected = []
            schema = schema.extend({
                vol.Optional(
                    CONF_CAMERA_MOBILE_LIVE_VIEW,
                    default=[camera_id for camera_id in selected
                             if camera_id in self._eligible_mobile_cameras],
                ): cv.multi_select(self._eligible_mobile_cameras),
            })
        return self.async_show_form(
            step_id="polling",
            data_schema=schema,
            errors=errors,
            last_step=True,
        )
