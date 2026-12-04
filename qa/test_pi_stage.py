"""PI connection, referencing and fallback against fake GCS controllers."""
from datetime import datetime, timezone
import os
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event
from types import MethodType, SimpleNamespace
import unittest
from unittest.mock import patch

from backend.drivers.hardware import AcquisitionCancelled, HardwareError, PIStage, PIServoStage
from backend.models import RunRequest
from backend.worker import Engine, shutdown_engine
from qt_frontend.backend_api import validate_command
from qt_frontend.window import MainWindow


class FakeGCS:
    def __init__(self, model='C-863.12', stage='M-414.3PD'):
        self.model = model
        self.stage = stage
        self.position = 120.0
        self.velocity = 10.0
        self.servo = False
        self.referenced = False
        self.writes = []
        self.closed = False
        self.reply = b''

    def EnumerateUSB(self, mask):
        return [f'PI {self.model.split(".")[0]} Mercury SN 00123'] if self.model.startswith(mask) else []

    def ConnectUSB(self, description):
        self.description = description

    def CloseConnection(self):
        self.closed = True

    def ReadGCSCommand(self, command):
        op = command.split()[0]
        if op == '*IDN?':
            return f'PI,{self.model},123,1.0'
        if op == 'SAI?':
            return 'X'
        if op == 'ERR?':
            return '0'
        values = {'CST?': self.stage, 'TMN?': 0, 'TMX?': 300, 'SVO?': int(self.servo),
                  'FRF?': int(self.referenced), 'SPA?': 25, 'VEL?': self.velocity,
                  'POS?': self.position, 'MOV?': getattr(self, 'commanded', self.position), 'ONT?': 1}
        return f'X={values[op]}'

    def GcsCommandset(self, command):
        self.writes.append(command)
        op = command.split()[0]
        if op == 'SVO':
            self.servo = True
        if op in ('FRF', 'FPL'):
            self.referenced = True
            self.position = 150.0 if op == 'FRF' else 300.0
        if op == 'MOV':
            self.position = self.commanded = float(command.split()[-1])
        if op == 'VEL':
            self.velocity = float(command.split()[-1])

    def write(self, data):
        command = data.decode('ascii').strip()
        if '?' in command:
            self.reply = (self.ReadGCSCommand(command) + '\n').encode('ascii')
        else:
            self.GcsCommandset(command)

    def readline(self):
        reply, self.reply = self.reply, b''
        return reply

    close = CloseConnection


class UnpoweredGCS(FakeGCS):
    '''The controller answers, but the stage has no power: nothing moves and a motion error (-1024) is raised.'''
    def __init__(self, referenced=False):
        super().__init__()
        self.referenced = referenced; self.servo = referenced; self.error = '0'; self.target = None

    def ReadGCSCommand(self, command):
        op = command.split()[0]
        if op == 'ERR?':
            error, self.error = self.error, '0'
            return error
        if op == 'ONT?':
            return f'X={int(self.target is None or abs(self.target - self.position) < 1e-6)}'
        return super().ReadGCSCommand(command)

    def GcsCommandset(self, command):
        self.writes.append(command)
        op = command.split()[0]
        if op == 'SVO':
            self.servo = True
        elif op in ('FRF', 'MOV'):
            self.target = float(command.split()[-1]) if op == 'MOV' else None
            self.error = '0'   # accepted; the motion error follows once the axis fails to move
            self._fail = True

    def write(self, data):
        command = data.decode('ascii').strip()
        if command.startswith('POS?') and getattr(self, '_fail', False):
            self.error = '-1024'
        super().write(data)


class PIStageTests(unittest.TestCase):
    def test_servo_move_waits_for_the_stage_to_settle(self):
        # ON TARGET comes as soon as the profile ends; the encoder still reads 0.019 ps (2.8 um) short and creeps in.
        controller = FakeGCS()
        approach = iter([124.9972, 124.9985, 124.9993, 124.9998, 125.0, 125.0, 125.0, 125.0])
        def read(self, command, base=FakeGCS.ReadGCSCommand):
            if command.startswith('POS?') and self.writes and self.writes[-1].startswith('MOV'):
                self.position = next(approach, 125.0)
            return base(self, command)
        def commandset(self, command, base=FakeGCS.GcsCommandset):
            base(self, command)
            if command.startswith('MOV'):self.position = 124.9972
        controller.ReadGCSCommand = MethodType(read, controller); controller.GcsCommandset = MethodType(commandset, controller)
        with patch('serial.Serial', return_value=controller):
            stage = PIServoStage(dict(transport='serial', port='COM3', baudrate=115200))
            stage.referenced = True; stage.motor_on = True; controller.servo = True; controller.referenced = True
            shown = []
            stop = Event(); wait = stop.wait
            stop.wait = lambda seconds: (shown.append(stage.position_mm), wait(seconds))[1]  # what a status poll would show
            stage.move_to(125.0, stop)
        self.assertAlmostEqual(stage.position_mm, 125.0, places=6)
        # While settling, the reported position follows the axis in (no jump from the last in-motion reading).
        settling = [value for value in shown if value is not None and 124.99 < value < 125.0]
        self.assertGreaterEqual(len(settling), 2, shown)
        self.assertEqual(settling, sorted(settling), shown)

    def test_servo_move_waits_for_the_target_count_not_one_short(self):
        # The controller rounds 125.0003 mm to the 0.5 um count 125.0005 (MOV?). After ON TARGET the encoder sits one
        # count short for a while before the servo pulls it in: that is not yet the end position.
        controller = FakeGCS()
        approach = iter([125.0] * 12 + [125.0005])
        def read(self, command, base=FakeGCS.ReadGCSCommand):
            if command.startswith('POS?') and self.writes and self.writes[-1].startswith('MOV'):
                self.position = next(approach, 125.0005)
            return base(self, command)
        def commandset(self, command, base=FakeGCS.GcsCommandset):
            base(self, command)
            if command.startswith('MOV'):self.commanded = 125.0005; self.position = 125.0
        controller.ReadGCSCommand = MethodType(read, controller); controller.GcsCommandset = MethodType(commandset, controller)
        with patch('serial.Serial', return_value=controller):
            stage = PIServoStage(dict(transport='serial', port='COM3', baudrate=115200))
            stage.referenced = True; stage.motor_on = True; controller.servo = True; controller.referenced = True
            stage.move_to(125.0003, Event())
        self.assertAlmostEqual(stage.position_mm, 125.0005, places=6)

    def test_velocity_capped_at_the_stage_datasheet_maximum(self):
        # Controller limit (SPA 0xA) set to 100 mm/s on both: the stepper M-414.32S must still stop at 6 mm/s.
        for cls, model, stage_model, top in ((PIStage, 'C-663.12', 'M-414.32S', 6.0), (PIServoStage, 'C-863.12', 'M-414.3PD', 100.0)):
            controller = FakeGCS(model, stage_model)
            controller.ReadGCSCommand = MethodType(lambda self, command, read=FakeGCS.ReadGCSCommand:
                                                   'X 0XA=100' if command.startswith('SPA?') else read(self, command), controller)
            with patch('serial.Serial', return_value=controller):
                stage = cls(dict(transport='serial', port='COM3', baudrate=115200))
            self.assertEqual(stage.max_velocity_mm_s, top)
            result = stage.set_velocity(150.0)
            self.assertTrue(result['clamped']); self.assertEqual(result['velocity_mm_s'], top); self.assertEqual(result['max_velocity_mm_s'], top)
            result = stage.set_velocity(top / 2)
            self.assertFalse(result['clamped']); self.assertEqual(result['velocity_mm_s'], top / 2)

    def test_unpowered_stage_reference_says_to_check_the_power_supply(self):
        controller = UnpoweredGCS()
        with patch('serial.Serial', return_value=controller), patch.object(PIServoStage, 'STALL_S', .3):
            stage = PIServoStage(dict(transport='serial', port='COM3', baudrate=115200))
            with self.assertRaises(HardwareError) as caught:
                stage.reference(Event())
        message = str(caught.exception)
        self.assertIn('-1024', message)
        self.assertIn('power supply', message)
        self.assertFalse(stage.referenced)

    def test_unpowered_stage_move_stops_early_with_the_hint(self):
        controller = UnpoweredGCS(referenced=True)
        with patch('serial.Serial', return_value=controller), patch.object(PIServoStage, 'STALL_S', .3):
            stage = PIServoStage(dict(transport='serial', port='COM3', baudrate=115200))
            stage.referenced = True; stage.motor_on = True
            with self.assertRaises(HardwareError) as caught:
                stage.move_to(125.0, Event())
        message = str(caught.exception)
        self.assertIn('before reaching 125.000 mm', message)
        self.assertIn('power supply', message)

    def test_servo_usb_connect_reference_and_move(self):
        controller = FakeGCS()
        with patch('backend.drivers.pi_usb.pi_device', return_value=controller) as device:
            stage = PIServoStage(dict(transport='usb', usb_device='PI C-863 Mercury SN 00123'))
        self.addCleanup(stage.close)
        device.assert_called_once_with('C-863.12', '')
        self.assertEqual(controller.writes, [])
        self.assertFalse(stage.referenced)
        self.assertTrue(stage.position_sensor)
        with self.assertRaises(HardwareError):
            stage.move_to(135, Event())
        self.assertEqual(controller.writes, [])
        stage.reference(Event())
        self.assertEqual(controller.writes, ['SVO X 1', 'FRF X'])
        stage.move_to(135, Event())
        self.assertEqual(stage.position_mm, 135)
        self.assertEqual(controller.writes[-1], 'MOV X 135')
        with self.assertRaises(ValueError):
            stage.move_to(301, Event())
        self.assertEqual(controller.writes[-1], 'MOV X 135')

    def test_serial_checks_both_models_before_motion(self):
        for controller in (FakeGCS('C-663.12'), FakeGCS(stage='M-414.32S')):
            with self.subTest(model=controller.model, stage=controller.stage):
                with patch('serial.Serial', return_value=controller):
                    with self.assertRaises(ValueError):
                        PIServoStage(dict(transport='serial', port='COM3'))
                self.assertTrue(controller.closed)
                self.assertEqual(controller.writes, [])

    def test_cancelled_servo_reference_halts_axis(self):
        controller = FakeGCS()
        with patch('serial.Serial', return_value=controller):
            stage = PIServoStage(dict(transport='serial', port='COM3', baudrate=115200))
        self.addCleanup(stage.close)
        stop = SimpleNamespace(is_set=lambda: False, wait=lambda timeout: True)
        with self.assertRaises(AcquisitionCancelled):
            stage.reference(stop)
        self.assertEqual(controller.writes, ['SVO X 1', 'FRF X', 'HLT X'])
        self.assertFalse(stage.referenced)

    def test_legacy_stage_still_references_to_positive_limit(self):
        controller = FakeGCS('C-663.12', 'M-414.32S')
        with patch('serial.Serial', return_value=controller):
            stage = PIStage(dict(transport='serial', port='COM3'))
        self.addCleanup(stage.close)
        stage.reference(Event())
        self.assertEqual(controller.writes, ['SVO X 1', 'FPL X'])
        self.assertFalse(stage.position_sensor)

    def test_worker_defaults_profiles_and_experiment_metadata(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, KERR_STATE_DIR=folder))
        engine = Engine(Queue())
        self.addCleanup(shutdown_engine, engine)
        engine.saved = {'hardware': dict(zero_mm=111, velocity_mm_s=4)}
        self.assertEqual(engine.devices.status()['stage']['config']['driver'], 'pi_c86312')

        def connect(controller, **config):
            data = validate_command('device_connect', dict(device='stage', port='COM3', **config))
            with patch('serial.Serial', return_value=controller):
                return engine.handle('device_connect', data)['stage']

        servo = FakeGCS()
        stage = connect(servo)
        self.assertEqual(stage['controller_model'], 'C-863.12')
        self.assertEqual(stage['zero_mm'], 150)
        self.assertEqual(servo.writes, [])
        request = RunRequest(request_id='test', segments=[dict(start=0, end=1, step=1)])
        metadata = engine.metadata(request.model_dump(), engine.make_scan_plan(request), 'test', datetime.now(timezone.utc))
        stage_info = metadata['instrument']['stage']
        self.assertEqual(stage_info['model'], 'M-414.3PD')
        self.assertEqual(stage_info['position_source'], 'rotary_encoder')
        self.assertTrue(stage_info['position_sensor'])
        engine.stage.reference(Event())
        servo.position = 140
        engine.handle('zero', {})
        engine.handle('stage_velocity', {'velocity_mm_s': 8})
        engine.handle('device_disconnect', {'device': 'stage'})

        stepper = FakeGCS('C-663.12', 'M-414.32S')
        stage = connect(stepper, driver='pi_c66312')
        self.assertEqual(stage['zero_mm'], 111)
        self.assertEqual(stepper.velocity, 4)
        engine.handle('device_disconnect', {'device': 'stage'})
        stage = connect(FakeGCS())
        self.assertEqual(stage['zero_mm'], 140)
        self.assertEqual(stage['velocity_mm_s'], 8)

    def test_relative_steps_do_not_add_up_the_encoder_rounding(self):
        # The C-863 rounds every target to its 0.5 um grid: +1 ps (299.79 counts) is moved as 300 counts. Stepping from
        # the position reached would add 0.69 fs per click; stepping from the last target keeps within half a count.
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, KERR_STATE_DIR=folder))
        engine = Engine(Queue())
        self.addCleanup(shutdown_engine, engine)
        controller = FakeGCS()
        def commandset(self, command, base=FakeGCS.GcsCommandset):
            base(self, command)
            if command.startswith('MOV'):self.position = self.commanded = round(self.commanded * 2000) / 2000
        controller.GcsCommandset = MethodType(commandset, controller)
        data = validate_command('device_connect', dict(device='stage', port='COM3'))
        with patch('serial.Serial', return_value=controller):
            engine.handle('device_connect', data)
        engine.stage.reference(Event())
        engine.handle('zero', {})
        ids = iter(range(1000))
        def move(delay, relative):
            request = dict(delay_ps=delay, relative=relative, request_id=f'move-{next(ids)}')   # a repeated id is a retry
            engine.handle('move', validate_command('move', request))
            engine.job.join(5)
            return engine.to_delay(engine.stage.position_mm)
        for _ in range(100):
            reached = move(1, True)
        self.assertAlmostEqual(reached, 100, delta=0.0017)    # half a count; adding up would give 100.069
        # A move made elsewhere (here an absolute one) is the new start; so is a stage that no longer stands there.
        self.assertAlmostEqual(move(10.5, False), 10.5, delta=0.0017)
        self.assertAlmostEqual(move(0.1, True), 10.6, delta=0.0017)
        controller.position = engine.stage.position_mm = engine.to_mm(20.0)
        self.assertAlmostEqual(move(1, True), 21.0, delta=0.0017)

    def test_usb_startup_tries_servo_before_stepper(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, KERR_STATE_DIR=folder))
        engine = Engine(Queue())
        self.addCleanup(shutdown_engine, engine)
        models = {'C-863.12': FakeGCS(), 'C-663.12': FakeGCS('C-663.12', 'M-414.32S')}
        with patch('backend.drivers.pi_usb.pi_device', side_effect=lambda model, dll: models[model]):
            choices = engine.handle('device_pi_usb', validate_command('device_pi_usb', {}))
            selected = engine.handle('device_pi_usb', validate_command('device_pi_usb', {'driver': 'pi_c66312'}))
        self.assertEqual([item['driver'] for item in selected['devices']], ['pi_c66312'])
        for fail_preferred in (False, True):
            attempts = []

            def dispatch(command, data, success, failure):
                if command == 'device_pi_usb':
                    return success(choices)
                attempts.append(data['driver'])
                if data['driver'] == 'pi_c86312' and fail_preferred:
                    return failure({'message': 'Unconfigured stage'})
                return success({})

            view = SimpleNamespace(
                _selected_source='hardware', _auto_connect_results=[], _auto_connecting={'stage'},
                _on_connecting_changed=lambda: None, show_toast=lambda *args: None,
                controller=SimpleNamespace(dispatch=dispatch, request_status=lambda: None),
            )
            view._auto_connect_next = MethodType(MainWindow._auto_connect_next, view)
            view._auto_connect_next(['stage'])
            self.assertEqual(attempts, ['pi_c86312', 'pi_c66312'] if fail_preferred else ['pi_c86312'])
            self.assertEqual(view._auto_connect_results, ['Delay stage connected'])
