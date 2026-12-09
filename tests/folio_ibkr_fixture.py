"""Run the real Folio daemon with deterministic TWS callbacks and no external connection."""

import httpx
from flex_fixture import FlexApi

import folio.service
from folio.cli import daemon
from folio.flex import FlexClient
from folio.ibkr import IbkrConnector
from ibkr_tws_http.app import create_app
from ibkr_tws_http.config import Settings
from ibkr_tws_http.mock_tws import create_mock_gateway


class MockConnector(IbkrConnector):
    def __init__(self, connection, **kwargs):
        settings = Settings.load(connection.ibkr_config)
        super().__init__(connection, app=create_app(settings, create_mock_gateway(settings.tws)))
        if connection.flex:
            self.flex = FlexClient(
                connection.flex,
                settings.exposure,
                transport=httpx.MockTransport(FlexApi().handle),
                env_file=kwargs["settings"].config_path.parent / ".env.local",
                pace=0,
            )


folio.service.IbkrConnector = MockConnector
daemon()
