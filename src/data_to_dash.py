import json
from typing import List, Dict
import asyncio
from websockets.asyncio.server import ServerConnection, broadcast
import websockets
from configparser import ConfigParser
import time
import logging
import board
from digitalio import DigitalInOut, Direction
import adafruit_max31865

logger = logging.getLogger(__name__)

class DataSender:
    def __init__(self, config: ConfigParser, data_buf: List[List[int]], valve_state_buf: List[List[int]]):
        self.config        = config
        self.delay         = int(config["general"]["dash_send_delay_ms"])
        self.data_buf = data_buf
        self.clients: Dict[int, ServerConnection] = {}
        self.VALVE_RESET_SECS = int(self.config['general']['reset_valves_min']) * 60
        self.running = False
        self.valve_state_buf = valve_state_buf
        spi = board.SPI()
        cs = DigitalInOut(board.D5)  
        self.rtd_sensor = adafruit_max31865.MAX31865(spi, cs,wires=3)
        self.latest_rtd_temp = None
        
    async def __aenter__(self):
        self.running = True
        self.task = asyncio.create_task(self._start_sending())
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        self.running = False
        await self.task

    async def _sample_data_to_operator(self):
        message = self._construct_message()
        message = json.dumps(message)
        for client in list(self.clients.values()):
            logger.info(f"Sending data to {client.id}")
            try:
                await client.send(message)
            except websockets.ConnectionClosed as e:
                print(f"Connection closed: {e.code} - {e.reason}")
                await self._remove_client(client)
            except Exception as e:
                logger.error(e)
        logger.debug(f"Sent: {str(message)[:40]}")

    async def add_client(self, client: ServerConnection):
        logger.info(f"Added client {client.id}")
        self.clients[client.id] = client

    async def _remove_client(self, client: ServerConnection):
        del self.clients[client.id]

    async def _start_sending(self):
        while self.running:
            if self.data_buf[0] and self.valve_state_buf[0]:
                await self._sample_data_to_operator()
            else:
                logger.debug("Nothing in buffer")
            await asyncio.sleep(self.delay / 1000)

    async def send_message(self, websocket: ServerConnection, message: str):
        data = {
            "sensors": [],
            "states": [],
            "console": message
        }
        payload = json.dumps(data)
        logger.info(f"Sending message: '{message}'")
        await websocket.send(payload)
        
    async def broadcast_message(self, message: str):
        data = {
            "sensors": [],
            "states": [],
            "console": message
        }
        payload = json.dumps(data)
        logger.info(f"Broadcasting message: '{message}'")
        broadcast(self.clients.values(), payload)

    def get_latest_rtd_temperature(self):
        temp = 0
        if (self.latest_rtd_temp != None):
            temp = round(self.latest_rtd_temp,3)
        return temp

    def _read_rtd_temperature(self):
        try:
            self.latest_rtd_temp = self.rtd_sensor.temperature
        except Exception as e:
            logger.error(f"Failed to read RTD temperature: {e}")
        return self.latest_rtd_temp

    # Which config.ini sensor goes in which dashboard slot. The position in each list is the
    # sensor_id quonkboard sees (e.g. pts[0] is cc_pt in prometheus_configs.json).
    # rtds slot 0 is the MAX31865 RTD, so it isn't listed here.
    DASH_PTS = ["pres_1", "pres_2", "pres_3", "pres_4", "pres_5", "pres_6"]
    DASH_LCS = ["b_load_1", "s_load_1", "k_load_3", "k_load_4"]
    DASH_TCS = ["thermo_1", "thermo_2"]

    def _readings(self, buf_data, keys, first_id=0):
        # Look each sensor up by its config.ini name, so the order of [sensor_channel_mapping]
        # doesn't matter. A sensor missing from the config is sent as None.
        index = {key: i for i, key in enumerate(self.config["sensor_channel_mapping"].keys())}
        return [
            {
                "sensor_id": first_id + n,
                "reading": buf_data[index[key]] if key in index else None,
            }
            for n, key in enumerate(keys)
        ]

    def _construct_message(self):
        buf_data = self.data_buf[0]
        states = self.valve_state_buf[0]
        temp = self._read_rtd_temperature()
        return {
            "rtds": {
                "type": "SensorValue",
                "group_id": 0,
                "readings": [{"sensor_id": 0, "reading": temp}]
                            + self._readings(buf_data, self.DASH_TCS, first_id=1)
            },
            "pts": {
                "type": "SensorValue",
                "group_id": 1,
                "readings": self._readings(buf_data, self.DASH_PTS)
            },
            "lcs": {
                "type": "SensorValue",
                "group_id": 2,
                "readings": self._readings(buf_data, self.DASH_LCS)
            },
            "driver": {
                "type": "DriverValue",
                "values": [bool(state) for state in states]
            }
        }
