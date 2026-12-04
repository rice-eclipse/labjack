from labjack import ljm
from configparser import ConfigParser
import logging
import asyncio
from data_to_dash import DataSender
import numpy as np
from typing import List
import csv
import datetime as dt


logger = logging.getLogger(__name__)

class LabjackInterface():
    # Driver numbers the ignition sequences open. Each must match the port the valve is plugged
    # into on that engine's test day (and the driver number in quonkboard's *_configs.json).
    # Drivers 4 and 5 are the only 24 V outputs and are kept for the remote purge valves.
    # See [driver_mapping] in config.ini for driver -> LabJack pin.
    IGNITER = "6"
    PROMETHEUS_OX_FILL = "0"
    PROMETHEUS_FUEL_FILL = "8"
    SPHINX_FUEL_RUN = "0"
    SPHINX_NITROUS_RUN = "3"

    def __init__(self, config: ConfigParser, data_sender: DataSender, data_buf: List[List[int]], valve_state_buf = List[int]):
        self.handle = ljm.openS("T7", "USB", "ANY")
        # try:
        #     ljm.eStreamStop(self.handle)
        #     ljm.close(self.handle)
        # finally:
        #     self.handle = ljm.openS("T7", "USB", "ANY")
        self.config = config
        self.sample_rate = int(self.config["general"]["sample_rate"])
        self.reads_per_sec = int(self.config["general"]["reads_per_sec"])
        self.num_channels = len(self.config["sensor_channel_mapping"].keys())
        self.offsets, self.scales = self._load_calibration()
        self.valve_pins = self._load_valve_pins()
        self.data_sender = data_sender
        self._clear_drivers()
        self._stream_setup()
        self.running = False
        self.task = None
        self.data_buf = data_buf
        self.valve_state_buf = valve_state_buf
        self.e_index = self._get_emergency_sensor_index() 
        self.total_samples_read = 0
        self.csv_writer = None
        self.csv_fd = None
        self.ignition_in_progress = False
        

        # TODO: Why was the emergency check commented out earlier?
        
    async def __aenter__(self):
        self.running = True
        filename = f"../data/{dt.datetime.now().strftime('%m_%d_%Y_%H-%M-%S')}.csv"
        self.csv_fd = open(filename, "x")
        self.csv_writer = csv.writer(self.csv_fd)
        logger.info(f"Created new file: {filename}")
        cols = ["Time (s)"]
        for sensors in self.config["sensor_channel_mapping"]:
            cols.append(sensors)
        cols.append("rtd_external")
        self.csv_writer.writerow(cols)
        self.task = asyncio.create_task(self._read_labjack_data())
        return self
    
    async def __aexit__(self, exc_type, exc_value, traceback):
        self.running = False
        if exc_type != None:
            logger.error(f"Labjack interface closed, exception:\n{exc_value}\n\n{traceback}")
        await self.task
        try:
            self._clear_drivers()
        except:
            pass
        ljm.eStreamStop(self.handle)
        ljm.close(self.handle)
        self.csv_fd.close()
        
    async def _read_labjack_data(self):
        while self.running:
            await self._write_data_to_sd(await self._sample_data())
            await asyncio.sleep(0.001)
            
    async def _sample_data(self):
        max_reads = 15 # In case of extreme loopback lag allow max of 15 new rows
        new_rows = []
        for i in range(max_reads):
            read_val = ljm.eStreamRead(self.handle)
            new_rows += list(read_val[0])
            samples_in_ljm_buff = read_val[2]
            # print(samples_in_ljm_buff)
            # self.check_for_emergency(new_rows)
            self.total_samples_read += 1
            if self.total_samples_read % 1000 == 0: logger.info(f"{self.total_samples_read} samples obtained")
            if samples_in_ljm_buff == 0:
                break
        await self._update_valve_states()
        return new_rows

    def _load_calibration(self):
        # Every sensor in [sensor_channel_mapping] needs <name>_offset and <name>_scale in
        # [conversion]. Refuse to start if any are missing, rather than logging raw volts.
        conversion = self.config["conversion"]
        sensors = list(self.config["sensor_channel_mapping"].keys())
        missing = [f"{s}_{part}" for s in sensors for part in ("offset", "scale")
                   if f"{s}_{part}" not in conversion]
        if missing:
            raise ValueError(f"config.ini [conversion] is missing: {', '.join(missing)}")
        offsets = np.array([float(conversion[f"{s}_offset"]) for s in sensors])
        scales = np.array([float(conversion[f"{s}_scale"]) for s in sensors])
        return offsets, scales

    def _voltages_to_values(self, sensor_vals: np.ndarray):
        # value = (volts - offset) / scale, per sensor. Works on one row or many
        # (the last axis is always the sensors, in [sensor_channel_mapping] order).
        if sensor_vals.size == 0: return []
        return np.round((sensor_vals - self.offsets) / self.scales, 5).tolist()
    
    async def _write_data_to_sd(self, data: List[int]):
        num_new_rows = int(len(data) / self.num_channels)
        if num_new_rows == 0:
            return
        start_time   = (self.total_samples_read - num_new_rows) / self.sample_rate
        end_time     = (self.total_samples_read - 1) / self.sample_rate
        timestamps   = np.round(np.linspace(start_time, end_time, num_new_rows), 5)

        dataR        = np.asarray(data).reshape(num_new_rows, self.num_channels)
        try:
            write_data   = np.column_stack((np.transpose(timestamps), self._voltages_to_values(dataR)))
        except Exception as e:
            logger.error(e)
            return
        
        self.data_buf[0] = write_data[-1].tolist()[-self.num_channels:]
        latest_rtd = self.data_sender.get_latest_rtd_temperature()
        rtd_col = np.full((num_new_rows, 1), 0.0 if latest_rtd is None else latest_rtd)
        write_data = np.column_stack((write_data, rtd_col))
        self.csv_writer.writerows(write_data)
    
    def _clear_drivers(self):
        for driver in self.config["driver_mapping"]:
            ljm.eWriteName(self.handle, self.config["driver_mapping"][driver], 0)
    
    def _stream_setup(self):
        
        aScanListNames = list(self.config["sensor_channel_mapping"].values())
        aScanList = ljm.namesToAddresses(self.num_channels, aScanListNames)[0]
        scansPerRead = self.sample_rate // self.reads_per_sec

        reg_names = ["STREAM_TRIGGER_INDEX", "STREAM_CLOCK_SOURCE", "STREAM_RESOLUTION_INDEX", "STREAM_SETTLING_US"]
        reg_values = [0, 0, 0, 0]
        # Set up EVERY scanned channel explicitly. The T7 keeps NEGATIVE_CH / RANGE from earlier
        # runs until it is power-cycled, so a channel we stop configuring would otherwise keep
        # whatever an old config gave it.
        #  - listed in [sensor_negative_channels]: differential, default range 1 (+/-1 V)
        #  - everything else: single-ended (NEGATIVE_CH 199 = GND), default range 10 (+/-10 V)
        # A sensor listed under [sensor_ranges] in config.ini overrides its default range.
        SINGLE_ENDED = 199
        sensor_ranges = self.config["sensor_ranges"] if self.config.has_section("sensor_ranges") else {}
        negatives = self.config["sensor_negative_channels"]
        for chan, ain in self.config["sensor_channel_mapping"].items():
            if chan in negatives:
                negative_ch = int(negatives[chan][3:])
                default_range = 1
            else:
                negative_ch = SINGLE_ENDED
                default_range = 10
            reg_names.append(ain + "_NEGATIVE_CH")
            reg_values.append(negative_ch)
            reg_names.append(ain + "_RANGE")
            reg_values.append(float(sensor_ranges.get(chan, default_range)))
        numFrames = len(reg_names)
        try:
            ljm.eWriteNames(self.handle, numFrames, reg_names, reg_values)
        except Exception as e:
            logger.error(f"Failed to configure LabJack channels: {e}")
            ljm.eStreamStop(self.handle)
            ljm.close(self.handle)
        if (int(ljm.eStreamStart(self.handle, scansPerRead, self.num_channels, aScanList, self.sample_rate))\
            != self.sample_rate):
            raise Exception("Failed to configure LabJack data stream!")
        
    async def ignition_sequence(self):
        self.ignition_in_progress = True
        for countdown in range(10, 0, -1):
            if not self.ignition_in_progress:
                break
            await self.data_sender.broadcast_message(f"Ignition in {countdown}...")
            await asyncio.sleep(1)
        if self.ignition_in_progress:
            await self.data_sender.broadcast_message(f"IGNITION IN PROGRESS")
            ljm.eWriteName(self.handle, self.config["driver_mapping"][self.IGNITER],1)
            for countdown in range(10, 0, -1):
                if not self.ignition_in_progress:
                    break
                await self.data_sender.broadcast_message(f"IGNITING FOR {countdown} MORE SECONDS")
                await asyncio.sleep(1)
        if not self.ignition_in_progress:
            await self.data_sender.broadcast_message(f"IGNITION CANCELED")
            logger.warning("Ignition canceled")
        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.IGNITER],0)

    async def sphinx_ignition_sequence_short(self):
        self.ignition_in_progress = True
        #TODO: Change countdown if needed
        for countdown in range(5, -1, -1):
            if not self.ignition_in_progress:
                break
            await self.data_sender.broadcast_message(f"Ignition in {countdown}...")
            await asyncio.sleep(1)
        if not self.ignition_in_progress:
            # Canceled during the countdown: nothing has opened yet, so open nothing.
            await self.data_sender.broadcast_message(f"IGNITION CANCELED")
            logger.warning("Ignition canceled during countdown")
            return
        #open nitrous/ox run

        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.SPHINX_NITROUS_RUN], True)
        #open ethanol valve
        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.SPHINX_FUEL_RUN], True)
        #time delay of 0.2s
        #TODO: change delay if needed
        for delay in range(1,0,-1):
            await asyncio.sleep(0.2)
        # fire for 2 seconds (skipped if canceled during the delay; the valves still close below)
        if self.ignition_in_progress:
            await self.data_sender.broadcast_message(f"IGNITION IN PROGRESS")
            ljm.eWriteName(self.handle, self.config["driver_mapping"][self.IGNITER],1)
            for countdown in range(1, 0, -1):
                    if not self.ignition_in_progress:
                        break
                    await self.data_sender.broadcast_message(f"IGNITING FOR {countdown} MORE SECONDS")
                    await asyncio.sleep(1.5)
        if not self.ignition_in_progress:
            await self.data_sender.broadcast_message(f"IGNITION CANCELED")
            logger.warning("Ignition canceled")
        
        #closes all ethanol, lower servovale, and ignition
        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.SPHINX_FUEL_RUN], False)
        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.SPHINX_NITROUS_RUN], False)
        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.IGNITER],0)
    
    async def sphinx_ignition_sequence_long(self):
        self.ignition_in_progress = True
        #TODO: Change countdown if needed
        for countdown in range(5, -1, -1):
            if not self.ignition_in_progress:
                break
            await self.data_sender.broadcast_message(f"Ignition in {countdown}...")
            await asyncio.sleep(1)
        if not self.ignition_in_progress:
            # Canceled during the countdown: nothing has opened yet, so open nothing.
            await self.data_sender.broadcast_message(f"IGNITION CANCELED")
            logger.warning("Ignition canceled during countdown")
            return
        #open ethanol and nitrous fill valve and turn on igniters
        await self.data_sender.broadcast_message(f"IGNITION IN PROGRESS")
        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.SPHINX_FUEL_RUN], True)
        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.SPHINX_NITROUS_RUN], True)
        #TODO: change delay if needed
        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.IGNITER],1)
        for countdown in range(4, -1, -1):
                if not self.ignition_in_progress:
                    break
                await self.data_sender.broadcast_message(f"IGNITING FOR {countdown} MORE SECONDS")
                await asyncio.sleep(1)
        if not self.ignition_in_progress:
            await self.data_sender.broadcast_message(f"IGNITION CANCELED")
            logger.warning("Ignition canceled")
        #closes all ethanol, lower servovalve, and ignition
        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.SPHINX_FUEL_RUN], False)
        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.SPHINX_NITROUS_RUN], False)
        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.IGNITER],0)

    async def proxima_ignition_sequence(self):
        self.ignition_in_progress = True
        for countdown in range(10, -1, -1):
            if not self.ignition_in_progress:
                break
            await self.data_sender.broadcast_message(f"Ignition in {countdown}...")
            await asyncio.sleep(1)
        if self.ignition_in_progress:
            #opens ox fill for 0.2 seconds
            await self.data_sender.broadcast_message(f"Opening ox fill")
            ljm.eWriteName(self.handle, self.config["driver_mapping"]["0"], True)
            for valve_delay in range(0,-1,-1):
                await self.data_sender.broadcast_message("Waiting for 0.2 seconds")
                await asyncio.sleep(0.2)
                
            await self.data_sender.broadcast_message(f"IGNITION IN PROGRESS")

            #turns on igniters
            ljm.eWriteName(self.handle, self.config["driver_mapping"][self.IGNITER],1)
            for countdown in range(20, -1, -1):
                if not self.ignition_in_progress:
                    break
                await self.data_sender.broadcast_message(f"IGNITING FOR {countdown} MORE SECONDS")
                await asyncio.sleep(1)
        if not self.ignition_in_progress:
            await self.data_sender.broadcast_message(f"IGNITION CANCELED")
            logger.warning("Ignition canceled")
        #closes nitrous feed valve (ox fill)
        ljm.eWriteName(self.handle, self.config["driver_mapping"]["0"], False)
        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.IGNITER],0)
        #closes ops pneumatic valve
        ljm.eWriteName(self.handle, self.config["driver_mapping"]["5"], False)


    async def prometheus_ignition_sequence(self):
        self.ignition_in_progress = True
        for countdown in range(10, -1, -1):
            if not self.ignition_in_progress:
                break
            await self.data_sender.broadcast_message(f"Ignition in {countdown}...")
            await asyncio.sleep(1)
        if self.ignition_in_progress:
            # messages in the timed window are not awaited, so they can't delay the valves
            #turns on igniter
            ljm.eWriteName(self.handle, self.config["driver_mapping"][self.IGNITER],1)
            asyncio.create_task(self.data_sender.broadcast_message("IGNITER ON - fuel/ox open in 1 second"))
            for i in range(0,-1,-1):
                await asyncio.sleep(1)
            #opens fuel/ox flow
            ljm.eWriteName(self.handle,self.config["driver_mapping"][self.PROMETHEUS_OX_FILL],True)
            ljm.eWriteName(self.handle,self.config["driver_mapping"][self.PROMETHEUS_FUEL_FILL],True)
            asyncio.create_task(self.data_sender.broadcast_message("FUEL/OX OPEN - closing in 5 seconds"))
            for i in range(0,-1,-1):
                await asyncio.sleep(5)
            #closes fuel/ox flow, turns off igniter
            ljm.eWriteName(self.handle,self.config["driver_mapping"][self.PROMETHEUS_OX_FILL],False)
            ljm.eWriteName(self.handle,self.config["driver_mapping"][self.PROMETHEUS_FUEL_FILL],False)
            ljm.eWriteName(self.handle, self.config["driver_mapping"][self.IGNITER],0)
            asyncio.create_task(self.data_sender.broadcast_message("FUEL/OX CLOSED, IGNITER OFF"))
            for countdown in range(10, -1, -1):
                if not self.ignition_in_progress:
                    break
                await asyncio.sleep(1)
        if not self.ignition_in_progress:
            await self.data_sender.broadcast_message(f"IGNITION CANCELED")
            logger.warning("Ignition canceled")
        ljm.eWriteName(self.handle, self.config["driver_mapping"][self.IGNITER],0)
    async def cancel_ignition(self):
        self.ignition_in_progress = False
        await self.data_sender.broadcast_message(f"Canceling ignition...")


    async def actuate(self, driver: int, value: bool):
        ljm.eWriteName(self.handle, driver, value)
        
    async def check_for_emergency(self, sensor_readings):
        if sensor_readings[-self.num_channels:][self.e_index] > int(self.config["proxima_emergency_shutdown"]["max_pressure"]):
            '''TODO: we probably need to bound this condition so invalid readings from the sensor being
               unplugged dont falsely trigger emergency'''
            self.strikes += 1
            if (self.strikes >= 3):
                # 3 bad values in a row -> emergency shutdown
                ljm.eWriteName(self.handle, self.config["proxima_emergency_shutoff"]["shutdown_valve"], 0)
                await self.data_sender.send("Emergency shutdown executed!")
        else:
            self.strikes = 0
            
    """
    Get the index to refer to the emergency shutdown indicating sensor by
    """
    def _get_emergency_sensor_index(self):
        idx = 0
        for sensor in self.config["sensor_channel_mapping"]:
            if sensor == self.config['proxima_emergency_shutdown']['sensor_name']:
                return idx
            idx += 1
        raise Exception("'sensor name' field of emergency config not found in sensors list")

    def _load_valve_pins(self):
        # [driver_mapping] in config.ini is the one place that says which pin each driver uses.
        # Writes look pins up there, and _update_valve_states reads them back the same way, so
        # changing a pin there moves both. Driver numbers must run 0..N with no gaps, because
        # Quonkboard reads the valve states as a list indexed by driver number.
        mapping = self.config["driver_mapping"]
        drivers = sorted(mapping, key=int)
        if [int(d) for d in drivers] != list(range(len(drivers))):
            raise ValueError(f"config.ini [driver_mapping] must number drivers 0..{len(drivers) - 1} "
                             f"with no gaps, got: {', '.join(drivers)}")
        pins = []
        for driver in drivers:
            pin = mapping[driver].strip().upper()
            bank, bit = pin[:3], pin[3:]
            if bank not in ("EIO", "CIO") or not bit.isdigit() or int(bit) > (7 if bank == "EIO" else 3):
                raise ValueError(f"config.ini [driver_mapping] driver {driver} = {mapping[driver]}: "
                                 f"must be EIO0-EIO7 or CIO0-CIO3")
            pins.append((bank, int(bit)))
        return pins

    async def _update_valve_states(self):
        # One entry per driver, in driver order: 1 if that driver's pin is high.
        banks = {
            "EIO": int(ljm.eReadName(self.handle, "EIO_STATE")),
            "CIO": int(ljm.eReadName(self.handle, "CIO_STATE")),
        }
        self.valve_state_buf[0] = [(banks[bank] >> bit) & 1 for bank, bit in self.valve_pins]
