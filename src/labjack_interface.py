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

    def _voltages_to_values(self, sensor_vals: np.ndarray):
        if sensor_vals.size == 0: return []
        n_sensors = sensor_vals.copy()
        sensor_keys = list(self.config['sensor_channel_mapping'].keys())
        for i, chan in enumerate(sensor_keys):
            key_prefix = chan[:6]
            is_two_dim = len(n_sensors.shape) == 2
            sensor_index = (slice(None), i) if is_two_dim else i
            offset_key = None
            scale_key = None

            if key_prefix == "thermo":
                offset_key = 'thermo_offset'
                scale_key = 'thermo_scale'
            elif key_prefix == "b_load":
                offset_key = 'big_lc_offset'
                scale_key = 'big_lc_scale'
            elif key_prefix == "k_load":
                offset_key = 'k_lc_offset'
                scale_key = 'k_lc_scale'
            elif key_prefix == "s_load":
                offset_key = 'small_lc_offset'
                scale_key = 'small_lc_scale'
            elif key_prefix == "strain":
                offset_key = 'strain_offset'
                scale_key = 'strain_scale'
            elif key_prefix[:4] == "pres":
                pt_num = chan[:6]
                offset_key = pt_num + '_offset'
                scale_key = pt_num + '_scale'

            if offset_key and scale_key:
                n_sensors[sensor_index] = np.round((sensor_vals[sensor_index] - float(self.config['conversion'][offset_key])) /\
                                                float(self.config['conversion'][scale_key]), 5)
    
        return n_sensors.tolist()
    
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
        for chan in self.config["sensor_negative_channels"].keys():
            reg_names.append(self.config["sensor_channel_mapping"][chan] + "_NEGATIVE_CH")
            reg_values.append(int(self.config["sensor_negative_channels"][chan][3:]))
            reg_names.append(self.config["sensor_channel_mapping"][chan] + "_RANGE")
            reg_values.append(1)
            """
            Differential inputs (load cells and strain gauges) require amplification.
            Setting to "1" sets a gain of 10x- increasing this will improve the precision of these
            values, at the expense of sample rate.
            """
        numFrames = len(reg_names)
        try:
            ljm.eWriteNames(self.handle, numFrames, reg_names, reg_values)
            #we are also amplifying the 0-5VDC BPS PT
            ljm.eWriteName(self.handle,"AIN64_RANGE",1)
        except Exception as e:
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
            ljm.eWriteName(self.handle, self.config["driver_mapping"][str(6)],1)
            for countdown in range(10, 0, -1):
                if not self.ignition_in_progress:
                    break
                await self.data_sender.broadcast_message(f"IGNITING FOR {countdown} MORE SECONDS")
                await asyncio.sleep(1)
        if not self.ignition_in_progress:
            await self.data_sender.broadcast_message(f"IGNITION CANCELED")
            logger.warning("Ignition canceled")
        ljm.eWriteName(self.handle, self.config["driver_mapping"][str(6)],0)

    async def sphinx_ignition_sequence_short(self):
        self.ignition_in_progress = True
        #TODO: Change countdown if needed
        for countdown in range(5, -1, -1):
            if not self.ignition_in_progress:
                break
            await self.data_sender.broadcast_message(f"Ignition in {countdown}...")
            await asyncio.sleep(1)
        #open nitrous/ox run

        ljm.eWriteName(self.handle, self.config["driver_mapping"]["5"], True)
        #open ethanol valve
        ljm.eWriteName(self.handle, self.config["driver_mapping"]["4"], True)
        #time delay of 0.2s
        #TODO: change delay if needed
        for delay in range(1,0,-1):
            await asyncio.sleep(0.2)
        # fire for 2 seconds
        await self.data_sender.broadcast_message(f"IGNITION IN PROGRESS")
        ljm.eWriteName(self.handle, self.config["driver_mapping"][str(6)],1)
        for countdown in range(1, 0, -1):
                if not self.ignition_in_progress:
                    break
                await self.data_sender.broadcast_message(f"IGNITING FOR {countdown} MORE SECONDS")
                await asyncio.sleep(1.5)
        if not self.ignition_in_progress:
            await self.data_sender.broadcast_message(f"IGNITION CANCELED")
            logger.warning("Ignition canceled")
        
        #closes all ethanol, lower servovale, and ignition
        ljm.eWriteName(self.handle, self.config["driver_mapping"]["4"], False)
        ljm.eWriteName(self.handle, self.config["driver_mapping"]["5"], False)
        ljm.eWriteName(self.handle, self.config["driver_mapping"][str(6)],0)
    
    async def sphinx_ignition_sequence_long(self):
        self.ignition_in_progress = True
        #TODO: Change countdown if needed
        for countdown in range(5, -1, -1):
            if not self.ignition_in_progress:
                break
            await self.data_sender.broadcast_message(f"Ignition in {countdown}...")
            await asyncio.sleep(1)
        #open ethanol and nitrous fill valve and turn on igniters
        await self.data_sender.broadcast_message(f"IGNITION IN PROGRESS")
        ljm.eWriteName(self.handle, self.config["driver_mapping"]["4"], True)
        ljm.eWriteName(self.handle, self.config["driver_mapping"]["5"], True)
        #TODO: change delay if needed
        ljm.eWriteName(self.handle, self.config["driver_mapping"][str(6)],1)
        for countdown in range(4, -1, -1):
                if not self.ignition_in_progress:
                    break
                await self.data_sender.broadcast_message(f"IGNITING FOR {countdown} MORE SECONDS")
                await asyncio.sleep(1)
        if not self.ignition_in_progress:
            await self.data_sender.broadcast_message(f"IGNITION CANCELED")
            logger.warning("Ignition canceled")
        #closes all ethanol, lower servovalve, and ignition
        ljm.eWriteName(self.handle, self.config["driver_mapping"]["4"], False)
        ljm.eWriteName(self.handle, self.config["driver_mapping"]["5"], False)
        ljm.eWriteName(self.handle, self.config["driver_mapping"][str(6)],0)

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
            ljm.eWriteName(self.handle, self.config["driver_mapping"][str(6)],1)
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
        ljm.eWriteName(self.handle, self.config["driver_mapping"][str(6)],0)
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
            ljm.eWriteName(self.handle, self.config["driver_mapping"][str(6)],1)
            asyncio.create_task(self.data_sender.broadcast_message("IGNITER ON - fuel/ox open in 1 second"))
            for i in range(0,-1,-1):
                await asyncio.sleep(1)
            #opens fuel/ox flow
            ljm.eWriteName(self.handle,self.config["driver_mapping"]["0"],True)
            ljm.eWriteName(self.handle,self.config["driver_mapping"]["8"],True)
            asyncio.create_task(self.data_sender.broadcast_message("FUEL/OX OPEN - closing in 5 seconds"))
            for i in range(0,-1,-1):
                await asyncio.sleep(5)
            #closes fuel/ox flow, turns off igniter
            ljm.eWriteName(self.handle,self.config["driver_mapping"]["0"],False)
            ljm.eWriteName(self.handle,self.config["driver_mapping"]["8"],False)
            ljm.eWriteName(self.handle, self.config["driver_mapping"][str(6)],0)
            asyncio.create_task(self.data_sender.broadcast_message("FUEL/OX CLOSED, IGNITER OFF"))
            for countdown in range(10, -1, -1):
                if not self.ignition_in_progress:
                    break
                await asyncio.sleep(1)
        if not self.ignition_in_progress:
            await self.data_sender.broadcast_message(f"IGNITION CANCELED")
            logger.warning("Ignition canceled")
        ljm.eWriteName(self.handle, self.config["driver_mapping"][str(6)],0)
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

    async def _update_valve_states(self):
        states = []
        statebin = format(int(ljm.eReadName(self.handle,"EIO_STATE")),'06b')
        for char in statebin:
            states.append(int(char))
        statebin = format(int(ljm.eReadName(self.handle,"CIO_STATE")),'04b')
        states = [(int(statebin[3])),(int(statebin[2])),(int(statebin[1]))] + states
        self.valve_state_buf[0] = states[::-1]
