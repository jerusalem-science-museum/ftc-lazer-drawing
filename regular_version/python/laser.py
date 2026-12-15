"""
Filename: laser.py
Purpose: Handle all the laser functions
Author: Amitai Ben Shalom
"""

import serial
import serial.tools.list_ports
from consts import *
import time


MAX_LOGGED_RECONNECT_FAILURES = 3


class Laser():

    def __init__(self, laser_cutting_pos, laser_cutting_size, logger):
        self.laser_cutting_pos = laser_cutting_pos
        self.laser_cutting_size = laser_cutting_size
        self.logger = logger

        self.drawing = False
        self.sent_init_params = False
        self.points = []
        self.frame_points = []
        self.index = 0
        self.mode = "user_points"  # user_points OR frame_points - which to send right now
        self.batch_size = POINTS_BATCH_SIZE

        self.last_time_sent_data = time.time()
        self.waiting_for_ack = False
        self.drawing_start_time = time.time()
        self.dc_motor_on = False
        self.last_dc_motor_time = time.time()

        self.arduino = None
        self.has_connected = False
        self.logged_reconnect_failures = 0
        self.next_connection_attempt = 0
        self.handshake_deadline = None
        self.waiting_for_params_ack = False
        self.response_buffer = b""


    def find_arduino_port(self):
        """
        Locate the Arduino's serial port (e.g., ttyUSB0 or ttyACM0 on Linux).
        """
        ports = serial.tools.list_ports.comports()

        for port in ports:
            if "Arduino" in port.description or "ttyUSB" in port.device or "ttyACM" in port.device:
                return port.device

        return None

    def open_serial_connection(self):
        """
        Open a serial connection to the specified port.
        """
        port = self.find_arduino_port()

        if port is None:
            return None

        return serial.Serial(port, BAUDRATE, timeout=0, write_timeout=1)

    def exist(self):
        return self.arduino is not None and self.sent_init_params

    def disconnect(self, reason):
        was_connected = self.exist()
        connection = self.arduino
        self.arduino = None
        self.sent_init_params = False
        self.waiting_for_params_ack = False
        self.response_buffer = b""
        if self.drawing:
            self.end_drawing()

        if connection is not None:
            try:
                connection.close()
            except OSError as error:
                reason = f"{reason} (could not close the serial port: {error})"

        self.next_connection_attempt = time.monotonic() + ARDUINO_RECONNECT_INTERVAL

        if was_connected:
            self.logger.error("Arduino connection lost: %s", reason)
        elif self.logged_reconnect_failures < MAX_LOGGED_RECONNECT_FAILURES:
            self.logged_reconnect_failures += 1
            self.logger.warning(
                "Arduino reconnect attempt %d failed: %s", self.logged_reconnect_failures, reason
            )
            if self.logged_reconnect_failures == MAX_LOGGED_RECONNECT_FAILURES:
                self.logger.info(
                    "Retrying the Arduino connection in the background with a %s-second delay. "
                    "Suppressing repeated failures until it reconnects.",
                    ARDUINO_RECONNECT_INTERVAL,
                )

    def read_response(self):
        if not self.arduino.is_open:
            raise serial.PortNotOpenError()
        available = self.arduino.in_waiting
        if available:
            self.response_buffer += self.arduino.read(available)

        line, newline, remaining = self.response_buffer.partition(b"\n")
        if newline:
            self.response_buffer = remaining
            return line.strip()

    def check_connection(self):
        """Poll the port and startup handshake from the UI loop."""
        try:
            if self.arduino is None:
                now = time.monotonic()
                if now < self.next_connection_attempt:
                    return "NO_ARDUINO"
                self.arduino = self.open_serial_connection()
                if self.arduino is None:
                    self.disconnect("Arduino not found")
                    return "NO_ARDUINO"
                self.handshake_deadline = time.monotonic() + ARDUINO_READY_TIMEOUT

            response = self.read_response()
            if self.waiting_for_params_ack:
                if response == b"OK":
                    self.waiting_for_params_ack = False
                    self.sent_init_params = True
                    self.has_connected = True
                    self.logged_reconnect_failures = 0
                    self.logger.info("Arduino connected on %s and acknowledged parameters", self.arduino.port)
                    return "READY"
                if response is not None:
                    self.disconnect(f"Expected parameter acknowledgement, received {response!r}")
                    return "NO_ARDUINO"
                if time.monotonic() >= self.handshake_deadline:
                    self.disconnect("Timed out waiting for parameter acknowledgement")
                    return "NO_ARDUINO"
                return "CONNECTING"

            if response == b"READY":
                self.sent_init_params = False
                self.send_initial_parameters()
                self.waiting_for_params_ack = True
                self.handshake_deadline = time.monotonic() + INIT_PARAMS_TIMEOUT
                return "CONNECTING"

            if self.exist():
                if response is not None:
                    self.logger.error("Unexpected response from Arduino: %r", response)
                    return "ERROR_UNEXPECTED_RESPONSE"
                return "READY"

            if time.monotonic() >= self.handshake_deadline:
                self.disconnect("Timed out waiting for READY")
                return "NO_ARDUINO"
            return "CONNECTING"
        except OSError as error:
            self.disconnect(error)
            return "NO_ARDUINO"
    
    def is_drawing(self):
        return self.drawing
    
    def send_values(self, *values, delay=False, delay_time=0.01):
        for value in values:
            encoded_value = f"{value}\n".encode()
            self.arduino.write(encoded_value)

        if delay:
            time.sleep(delay_time) # small delay

    def send_initial_parameters(self):
        x, y = self.laser_cutting_pos
        width, height = self.laser_cutting_size
        self.send_values("PARAMS")
        self.send_values(x, y, x + width, y + height, delay=True)
        self.send_values(LASER_POWER, FRAME_POWER, LASER_OFF_RATE, LASER_ON_RATE, FRAME_RATE, MAX_DC_MOTOR_TIME * 1000, delay=True)

    def reset(self):
        if not self.exist():
            return False
        try:
            self.send_values("RESET")
            return True
        except OSError as error:
            self.disconnect(error)
            return False

    def init_drawing(self, points, frame_points):
        if not self.exist():
            return False
        try:
            self.send_values("START")
        except OSError as error:
            self.disconnect(error)
            return False

        self.points = points
        self.frame_points = frame_points
        self.drawing = True
        self.drawing_start_time = time.time()
        self.waiting_for_ack = False
        self.dc_motor_on = False
        self.mode = "user_points"
        self.logger.info("Started drawing...")
        return True

    def get_status(self):
        line = self.read_response()
        if line == b"READY":
            self.disconnect("Arduino restarted during a drawing")
            return "ERROR_ARDUINO_DISCONNECTED"

        # Waiting for Arduino ACK (ack of finishing drawing the batch)
        if self.waiting_for_ack:
            if line is not None:
                if line == b"OK":
                    self.waiting_for_ack = False
                    self.last_time_sent_data = None
                else:
                    return "ERROR_UNEXPECTED_RESPONSE"

            elif time.time() - self.last_time_sent_data > ARDUINO_DRAWING_BATCH_TIMEOUT:
                self.send_values("RESET")
                return "RESET"  # timeout error, abort
            
            else:
                return "ACK"  # waiting for arduino to acknowlage batch
            
        if self.dc_motor_on:
            if time.time() - self.last_dc_motor_time > MAX_DC_MOTOR_TIME:
                self.dc_motor_on = False
                return "SUCCESS"
            return "DC_MOTOR"  # dc motor still on

        points = self.points if self.mode == "user_points" else self.frame_points

        if self.index >= len(points):
            # D_DONE means finished drawing the points of the user (without frame), now start sending frame points
            # F_DONE means finished all drawing (user points + frame), now start DC motor
            status = "D_DONE" if self.mode == "user_points" else "F_DONE"
            self.send_values(status)  # drawing done or frame done

            if status == "D_DONE":
                self.mode = "frame_points"
                self.index = 0
            
            elif status == "F_DONE":
                total_time = f"{(time.time() - self.drawing_start_time):.1f}"
                self.logger.error(f"Finished drawing in {total_time} seconds")
                # finished drawing (user points + frame), now start DC motor
                self.dc_motor_on = True
                self.last_dc_motor_time = time.time()

            self.waiting_for_ack = False
            return status  # done points list (user points or frame points)
        
        batch = points[self.index:self.index + self.batch_size]  # get batch and send it
        for point in batch:
            if point is None:
                self.send_values("None")
            else:
                x, y = point
                self.send_values(f"{x},{y}")

        self.send_values("B_DONE")  # batch done
        self.index += self.batch_size
        self.waiting_for_ack = True
        self.last_time_sent_data = time.time()
        return "ACK"  # waiting for arduino to acknowlage batch

    def end_drawing(self):
        self.drawing = False
        self.points.clear()
        self.frame_points.clear()
        self.index = 0
        self.mode = "user_points"
        self.waiting_for_ack = False
        self.dc_motor_on = False

    def check_on_laser(self):
        if not self.exist():
            return "NO_ARDUINO"
        
        if not self.drawing:
            return "NOT_DRAWING"
        
        try:
            status = self.get_status()

            if status in ["ERROR_UNEXPECTED_RESPONSE", "ERROR_ARDUINO_DISCONNECTED", "RESET", "SUCCESS"]:
                return status
            
            return "DRAWING"
        
        except OSError as error:
            self.disconnect(error)
            return "ERROR_ARDUINO_DISCONNECTED"
        

            
        


        
            


                
