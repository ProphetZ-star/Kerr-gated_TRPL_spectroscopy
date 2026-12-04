"""Explicit hardware adapters. No SDK imports, port opens or motion on startup."""
from pathlib import Path
import ctypes as ct
import math
import os
import re
import threading
import time
import numpy as np
from ..readout import default_readout,normalize_readout,readout_shape,spectrum_full_scale


class HardwareError(ConnectionError):
    '''link=False marks a command-level failure (rejected command, timeout, position check) on a device that is
    still talking to us; only link failures should take the device offline.'''
    def __init__(self, device, message, link=True):
        self.device=device;self.link=link
        super().__init__(message)


class AcquisitionCancelled(Exception):
    pass


def sdk_library(directory=''):
    if os.name!='nt':raise ValueError('Andor SDK2 requires Windows')
    folders=[Path(directory)] if directory else [Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Andor SDK',Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Andor SOLIS']
    files=[]
    for folder in folders:
        if folder.is_file():files.append(folder)
        else:
            files.extend(folder/name for name in ('atmcd64d.dll','Drivers/atmcd64d.dll','SDK/atmcd64d.dll'))
    path=next((p.resolve() for p in files if p.is_file() and p.name.lower()=='atmcd64d.dll'),None)
    if path is None:raise ValueError('64-bit Andor SDK2 not found. Choose the folder containing atmcd64d.dll.')
    # SOLIS ships atmcd64d.dll as an aggregate that plain-LoadLibrary()s atmcd64d_legacy.dll/_sdk3.dll;
    # add_dll_directory does not cover that lookup, so without PATH it reports zero cameras.
    folder=str(path.parent);entries=os.environ.get('PATH','').split(os.pathsep)
    if not any(os.path.normcase(e.rstrip('\\/'))==os.path.normcase(folder) for e in entries if e):os.environ['PATH']=folder+os.pathsep+os.environ.get('PATH','')
    cookie=os.add_dll_directory(folder)
    try:dll=ct.WinDLL(str(path))
    except Exception:cookie.close();raise
    signatures={'GetAvailableCameras':[ct.POINTER(ct.c_long)],'GetCameraHandle':[ct.c_long,ct.POINTER(ct.c_long)],'SetCurrentCamera':[ct.c_long],
                'Initialize':[ct.c_char_p],'GetDetector':[ct.POINTER(ct.c_int),ct.POINTER(ct.c_int)],'GetCameraSerialNumber':[ct.POINTER(ct.c_int)],
                'SetReadMode':[ct.c_int],'SetAcquisitionMode':[ct.c_int],'SetTriggerMode':[ct.c_int],'SetExposureTime':[ct.c_float],
                'SetImage':[ct.c_int]*6,'GetStatus':[ct.POINTER(ct.c_int)],'GetAcquiredData':[ct.POINTER(ct.c_int32),ct.c_ulong],
                'GetAcquisitionTimings':[ct.POINTER(ct.c_float)]*3,'SetFVBHBin':[ct.c_int],
                'GetTemperature':[ct.POINTER(ct.c_int)],'GetTemperatureRange':[ct.POINTER(ct.c_int)]*2,'SetTemperature':[ct.c_int],
                'IsCoolerOn':[ct.POINTER(ct.c_int)],'CoolerON':[],'CoolerOFF':[],'SetCoolerMode':[ct.c_int],
                'StartAcquisition':[],'AbortAcquisition':[],'ShutDown':[]}
    try:
        for name,args in signatures.items():
            func=getattr(dll,name);func.argtypes=args;func.restype=ct.c_uint
    except Exception:cookie.close();raise
    return dll,cookie,path


def sdk_check(dll,name,*args):
    code=getattr(dll,name)(*args)
    if code!=20002:raise HardwareError('camera',f'Andor SDK2 {name} failed ({code}); check camera power, USB and SDK driver.')


def camera_choices(directory=''):
    dll,cookie,path=sdk_library(directory)
    try:
        count=ct.c_long();sdk_check(dll,'GetAvailableCameras',ct.byref(count))
        return dict(cameras=[dict(index=i,label=f'Andor SDK2 camera {i}') for i in range(count.value)],dll_directory=str(path.parent))
    finally:cookie.close()


# Typical values from Andor's Newton CCD specification sheet, used only when the SDK reports no sensitivity (this
# camera's GetSensitivity returns 0 for every setting). Keyed by head-model prefix. Sensitivity is for pre-amp gain 1x
# (the 650,000 e- pixel well over the 16-bit range, ~10 e-/count) and scales as 1/gain; read noise is per horizontal
# readout speed in MHz.
DATASHEET={'DU920P_BEX2':dict(electrons_per_count_1x=10.0,read_noise_e={3.0:15.0,1.0:12.0,0.05:4.0})}


class AndorSDK2Camera:
    pixels=1024
    full_scale=65535
    source_mode='hardware'
    # GetTemperature return codes describe the cooler state rather than success/failure.
    TEMPERATURE_STATES={20034:'off',20035:'not_stabilized',20036:'stabilized',20037:'not_reached',20040:'drift'}

    def __init__(self,config):
        self.exposure_s=1.0;self.dll=None;self.cookie=None;self.initialized=False
        # The status poll reads the temperature while the owner thread exposes; SDK calls never interleave.
        self.lock=threading.RLock();self._temperature=(None,'unknown',0.)
        try:
            self.dll,self.cookie,self.path=sdk_library(config.get('dll_directory',''))
            count=ct.c_long();self.call('GetAvailableCameras',ct.byref(count))
            index=config.get('camera_index',0)
            if not 0<=index<count.value:raise ValueError('Selected Andor camera is not available')
            handle=ct.c_long();self.call('GetCameraHandle',index,ct.byref(handle));self.call('SetCurrentCamera',handle)
            self.call('Initialize',str(self.path.parent).encode('mbcs'));self.initialized=True
            width=ct.c_int();height=ct.c_int();self.call('GetDetector',ct.byref(width),ct.byref(height))
            # DU920P-BEX2-DD reports 1024 x 256; full-image readout uses rows 1-255 and FVB bins the whole chip.
            if width.value!=1024 or height.value<255:raise ValueError(f'This workbench requires a 1024-pixel-wide Newton CCD with at least 255 rows (detector reports {width.value} x {height.value})')
            self.rows=height.value
            number=ct.c_int();self.call('GetCameraSerialNumber',ct.byref(number));self.serial_number=number.value
            low=ct.c_int();high=ct.c_int();self.call('GetTemperatureRange',ct.byref(low),ct.byref(high));self.temperature_range=(low.value,high.value)
            cooler=ct.c_int();self.call('IsCoolerOn',ct.byref(cooler));self.cooler_on=bool(cooler.value)
            self.target_c=max(low.value,min(high.value,-60))
            head=ct.create_string_buffer(64)
            with self.lock:self.dll.GetHeadModel(head)
            self.head_model=head.value.decode(errors='replace')
            self.datasheet=next((v for k,v in DATASHEET.items() if self.head_model.upper().startswith(k)),None)
            # Fix the readout chain instead of inheriting the SDK's start-up state: this Newton comes up at
            # pre-amp gain 4x, where full vertical binning of a warm chip overflows (pixels read either bias
            # or 65535). AD channel 0, conventional amplifier, fastest horizontal speed, pre-amp gain 1x.
            self.call('SetADChannel',0);self.call('SetOutputAmplifier',0)
            self.readout_speeds=self._readout_speeds();self.speed_index=0
            self.call('SetHSSpeed',0,0)
            self.preamp_gains=self._preamp_gains();self.preamp_index=0
            self.call('SetPreAmpGain',0)
            self._update_noise_model()
            self.call('SetAcquisitionMode',1);self.call('SetTriggerMode',0)
            self.call('SetReadMode',0)
            self.readout=default_readout(self.rows)
            self.set_exposure(1.0)
        except Exception:self.close();raise

    def call(self,name,*args):
        with self.lock:sdk_check(self.dll,name,*args)

    def _preamp_gains(self):
        # Pre-amp gain factors by SDK index (1x, 2x, 4x on the Newton DU920P).
        count=ct.c_int();self.call('GetNumberPreAmpGains',ct.byref(count));gains=[]
        for index in range(count.value):
            value=ct.c_float();self.call('GetPreAmpGain',index,ct.byref(value));gains.append(float(value.value))
        return gains or [1.0]

    def _readout_speeds(self):
        # Horizontal readout speeds in MHz by SDK index (3, 1, 0.05 on the Newton DU920P), AD channel 0, conventional amplifier.
        count=ct.c_int();self.call('GetNumberHSSpeeds',0,0,ct.byref(count));speeds=[]
        for index in range(count.value):
            value=ct.c_float();self.call('GetHSSpeed',0,0,index,ct.byref(value));speeds.append(round(float(value.value),4))
        return speeds or [None]

    def set_preamp_gain(self,index):
        if not 0<=index<len(self.preamp_gains):raise ValueError(f'Pre-amp gain index must be 0…{len(self.preamp_gains)-1}')
        self.call('SetPreAmpGain',int(index));self.preamp_index=int(index)
        self._update_noise_model()
        return dict(index=self.preamp_index,gain=self.preamp_gains[self.preamp_index],gains=list(self.preamp_gains))

    def set_readout_speed(self,index):
        if not 0<=index<len(self.readout_speeds):raise ValueError(f'Readout speed index must be 0…{len(self.readout_speeds)-1}')
        self.call('SetHSSpeed',0,int(index));self.speed_index=int(index)
        # Not every pre-amp gain exists at every speed; keep the selected one if it does, else fall back to 1x.
        available=ct.c_int()
        with self.lock:code=self.dll.IsPreAmpGainAvailable(0,0,self.speed_index,self.preamp_index,ct.byref(available))
        if code==20002 and not available.value:self.call('SetPreAmpGain',0);self.preamp_index=0
        self._update_noise_model()
        return dict(index=self.speed_index,mhz=self.readout_speeds[self.speed_index],speeds=list(self.readout_speeds),
                    gain=self.preamp_gains[self.preamp_index])

    @property
    def readout_speed_mhz(self):return self.readout_speeds[self.speed_index]

    def _update_noise_model(self):
        '''Electrons per count and read noise for the selected speed and gain: the SDK's sensitivity when it reports
        one, else the datasheet's typical values for this head model, else unknown (None).'''
        measured=self._sensitivity()
        if measured is not None:
            self.electrons_per_count,self.sensitivity_source=measured,'sdk'
        elif self.datasheet is not None:
            self.electrons_per_count=self.datasheet['electrons_per_count_1x']/self.preamp_gains[self.preamp_index]
            self.sensitivity_source='datasheet'
        else:
            self.electrons_per_count,self.sensitivity_source=None,None
        noise=(self.datasheet or {}).get('read_noise_e') or {}
        speed=self.readout_speed_mhz
        self.read_noise_e=next((v for k,v in noise.items() if speed is not None and abs(k-speed)<1e-3),None)

    def _sensitivity(self):
        # Electrons per count from the SDK at the selected readout (AD channel 0, conventional amplifier, horizontal
        # speed and pre-amp gain). Older SDK builds lack GetSensitivity; this camera returns 0 (not stored).
        function=getattr(self.dll,'GetSensitivity',None)
        if function is None:return None
        value=ct.c_float()
        try:
            with self.lock:code=function(0,self.speed_index,0,self.preamp_index,ct.byref(value))
        except Exception:return None
        return float(value.value) if code==20002 and value.value>0 else None

    @property
    def temperature_c(self):return self.temperature()[0]

    @property
    def temperature_resolution_c(self):
        # GetTemperatureF reports fractional degrees; older SDK builds only have the whole-degree GetTemperature.
        return None if getattr(self.dll,'GetTemperatureF',None) is not None else 1.0

    def temperature(self):
        value,state,stamp=self._temperature
        if time.monotonic()-stamp>1:
            precise=getattr(self.dll,'GetTemperatureF',None)
            reading=ct.c_float() if precise is not None else ct.c_int()
            with self.lock:code=(precise or self.dll.GetTemperature)(ct.byref(reading))
            value,state=float(reading.value),self.TEMPERATURE_STATES.get(code,str(code))
            self._temperature=(value,state,time.monotonic())
        return value,state

    def capabilities(self):
        temperature,state=self.temperature()
        return dict(model='Andor Newton DU920P',shape=[255,1024],pixels=readout_shape(self.readout)[1],chip_pixels=1024,detector_rows=self.rows,
                    bit_depth=16,full_scale=spectrum_full_scale(self.readout),read_modes=['fvb','full_image'],source_mode='hardware',
                    temperature_c=temperature,temperature_state=state,cooler_on=self.cooler_on,target_temperature_c=self.target_c,
                    temperature_range_c=list(self.temperature_range),temperature_resolution_c=self.temperature_resolution_c,
                    readout=dict(self.readout),serial_number=str(self.serial_number),
                    # The SDK reports no read noise; it comes from the datasheet when this head model is known.
                    electrons_per_count=self.electrons_per_count,read_noise_e=self.read_noise_e,
                    sensitivity_source=self.sensitivity_source,head_model=self.head_model,
                    readout_speeds_mhz=list(self.readout_speeds),readout_speed_index=self.speed_index,readout_speed_mhz=self.readout_speed_mhz,
                    preamp_gains=list(self.preamp_gains),preamp_gain_index=self.preamp_index,preamp_gain=self.preamp_gains[self.preamp_index])

    def set_cooling(self,enabled,target_c):
        low,high=self.temperature_range;target=int(round(max(low,min(high,target_c))))
        self.call('SetTemperature',target);self.target_c=target
        if enabled:
            # Keep regulating after ShutDown so a disconnect or exit never warms the CCD abruptly.
            self.call('SetCoolerMode',1);self.call('CoolerON')
        else:self.call('CoolerOFF')
        self.cooler_on=bool(enabled);self._temperature=(None,'unknown',0.)
        return dict(enabled=self.cooler_on,target_c=target,requested_c=target_c,clamped=target!=round(target_c),range_c=[low,high])

    def set_readout(self,data):
        readout,notes=normalize_readout(data,self.rows)
        self.readout=readout
        return readout,notes

    def set_exposure(self,value):
        self.call('SetExposureTime',float(value))
        exposure=ct.c_float();accumulation=ct.c_float();kinetic=ct.c_float()
        self.call('GetAcquisitionTimings',ct.byref(exposure),ct.byref(accumulation),ct.byref(kinetic))
        self.exposure_s=float(exposure.value)

    def capture(self,exposure_s,readout,stop):
        """Full-chip frames for calibration; independent of the acquisition ROI/binning."""
        if stop.is_set():raise AcquisitionCancelled()
        self.call('SetReadMode',0 if readout=='fvb' else 4)
        height=1 if readout=='fvb' else 255
        if height>1:self.call('SetImage',1,1,1,1024,1,255)
        else:self.call('SetFVBHBin',1)
        return self._acquire(exposure_s,height,1024,stop)

    def capture_spectrum(self,exposure_s,stop):
        """One spectrum with the acquisition readout: returns (counts, saturated read pixels)."""
        if stop.is_set():raise AcquisitionCancelled()
        r=self.readout;rows,pixels=readout_shape(r)
        if r['mode']=='fvb' and r['x0']==0 and r['x1']==1023:
            self.call('SetReadMode',0);self.call('SetFVBHBin',r['hbin'])
        else:
            self.call('SetReadMode',4)
            vbin=r['y1']-r['y0']+1 if r['vbin']=='full' else r['vbin']
            self.call('SetImage',r['hbin'],vbin,r['x0']+1,r['x1']+1,r['y0']+1,r['y1']+1)
        image=self._acquire(exposure_s,rows,pixels,stop)
        return image.sum(axis=0,dtype=np.int64).astype(np.int32),int(np.count_nonzero(image>=self.full_scale))

    def _acquire(self,exposure_s,height,width,stop):
        self.set_exposure(exposure_s)
        if stop.is_set():raise AcquisitionCancelled()
        self.call('StartAcquisition')
        try:
            deadline=time.monotonic()+exposure_s+30
            while True:
                if stop.is_set():raise AcquisitionCancelled()
                status=ct.c_int();self.call('GetStatus',ct.byref(status))
                if status.value==20073:break
                if status.value!=20072:raise HardwareError('camera',f'Unexpected Andor status {status.value}')
                if time.monotonic()>deadline:raise HardwareError('camera','Andor exposure/readout timed out')
                stop.wait(.02)
            image=np.empty((height,width),dtype=np.int32)
            self.call('GetAcquiredData',image.ctypes.data_as(ct.POINTER(ct.c_int32)),image.size)
            return image
        finally:
            # Abort is also the SDK's normal cleanup for a cancelled single exposure.
            with self.lock:self.dll.AbortAcquisition()

    def close(self):
        if self.dll is not None and self.initialized:
            with self.lock:self.dll.AbortAcquisition();self.dll.ShutDown();self.initialized=False
        if self.cookie is not None:self.cookie.close();self.cookie=None


# PI GCS error codes that point at the hardware rather than at the command, with what to check.
PI_ERROR_HINTS={
    '-1024':"motion error: the motor did not follow, so the controller switched the servo off. Check that the stage's own "
            'power supply is connected and on, that transport locks are removed and that the motor cable is plugged in',
}


def pi_error(code):
    '''" (controller error N: what to check)" for a PI error code, "" for 0.'''
    code=str(code).strip()
    if code in {'','0'}:return ''
    hint=PI_ERROR_HINTS.get(code)
    return f' (controller error {code}: {hint})' if hint else f' (controller error {code})'


class PIStage:
    """C-663.12 / M-414.32S. POS is the profile-generator step count, not an encoder."""
    source_mode='hardware'
    position_source='controller_step_counter'
    position_sensor=False
    controller_model='C-663.12'
    expected_stage_model='M-414.32S'
    # Datasheet maximum velocity of the stage (unloaded); the controller's own limit (SPA 0xA) may be set higher.
    datasheet_max_velocity_mm_s=6.0
    reference_command='FPL'
    reference_target='positive limit switch'

    def __init__(self,config):
        self.port=None
        # One request/response at a time on the controller link, whichever thread asks.
        self.lock=threading.RLock()
        try:
            if config.get('transport','serial')=='usb':
                from .pi_usb import PIUSB
                self.port=PIUSB(config, self.controller_model)
            else:
                try:import serial
                except ImportError as exc:raise ValueError('Install the pyserial dependency to use COM ports') from exc
                self.port=serial.Serial(config['port'],baudrate=config.get('baudrate',38400),timeout=.5,write_timeout=.5)
            self.identity=self.query('*IDN?')
            if not re.search(r'\b'+re.escape(self.controller_model)+r'(?![\w.-])',self.identity,re.I):
                raise ValueError(f'Selected controller is not a PI {self.controller_model}: {self.identity}')
            axes=self.query('SAI?').split()
            self.axis=config.get('axis','').strip() or (axes[0] if len(axes)==1 else '')
            if not self.axis or self.axis not in axes:raise ValueError('Choose an axis reported by the PI controller: '+', '.join(axes))
            self.stage_model=self.query('CST? '+self.axis).rsplit('=',1)[-1].strip()
            if not re.search(r'\b'+re.escape(self.expected_stage_model)+r'(?![\w.-])',self.stage_model,re.I):
                raise ValueError(f'{self.controller_model} is not configured for {self.expected_stage_model}. '
                                 f'Select the stage in PIMikroMove first: {self.stage_model}')
            self.lower,self.upper=self.read_limits()
            # Motor/reference state is reported, not required: the Reference action activates and references the axis.
            self.motor_on=bool(self.value('SVO?'));self.referenced=self.motor_on and bool(self.value('FRF?'))
            # The lower of the controller limit and the stage's datasheet maximum: a stepper driven faster loses steps.
            self.max_velocity_mm_s=min(self.parameter(0xA),self.datasheet_max_velocity_mm_s)
            self.velocity_mm_s=self.value('VEL?')
            self.position_mm=self.value('POS?')
        except Exception:self.close();raise

    def read_limits(self):
        lower,upper=self.value('TMN?'),self.value('TMX?')
        if not 0<upper-lower<=300.1:
            raise HardwareError('stage', f'PI travel limits are incompatible with the 300 mm {self.expected_stage_model}', link=False)
        return lower,upper

    def parameter(self,number):
        answer=self.query(f'SPA? {self.axis} 0x{number:X}')
        try:value=float(answer.rsplit('=',1)[-1].strip())
        except ValueError as exc:raise HardwareError('stage','Unexpected PI response: '+answer) from exc
        if not math.isfinite(value) or value<=0:raise HardwareError('stage','PI controller reported an invalid parameter: '+answer)
        return value

    def set_velocity(self,requested):
        if not math.isfinite(requested) or requested<=0:raise ValueError('Velocity must be a positive number')
        applied=min(requested,self.max_velocity_mm_s)
        self.send(f'VEL {self.axis} {applied:.6g}')
        error=self.query('ERR?')
        if error!='0':raise HardwareError('stage','PI rejected the velocity (error '+error+')',link=False)
        self.velocity_mm_s=self.value('VEL?')
        return dict(velocity_mm_s=self.velocity_mm_s,requested_mm_s=requested,max_velocity_mm_s=self.max_velocity_mm_s,clamped=applied<requested)

    def travel_timeout(self,distance_mm):
        return 30+1.5*abs(distance_mm)/max(self.velocity_mm_s,1e-3)

    def reference(self,stop):
        if stop.is_set():raise AcquisitionCancelled()
        if not self.value('SVO?'):
            self.send(f'SVO {self.axis} 1')
            error=self.query('ERR?')
            if error!='0':raise HardwareError('stage','PI could not activate the motor'+pi_error(error),link=False)
        self.motor_on=True;self.referenced=False
        deadline=time.monotonic()+self.reference_timeout()
        failed=True
        try:
            self.send(f'{self.reference_command} {self.axis}')
            error=self.query('ERR?')
            if error!='0':raise HardwareError('stage','PI rejected the reference move'+pi_error(error),link=False)
            last=self.value('POS?');still_since=time.monotonic()
            while True:
                if stop.wait(.05):raise AcquisitionCancelled()
                self.position_mm=self.value('POS?')
                now=time.monotonic()
                if abs(self.position_mm-last)>self.STILL_MM:last=self.position_mm;still_since=now
                if self.value('FRF?'):break
                # Not moving and not referenced: the controller gave up (no limit switch, motion error). Say so now
                # instead of waiting for the timeout.
                if now-still_since>self.STALL_S:
                    error=self.query('ERR?')
                    raise HardwareError('stage',f'PI reference move stopped at {self.position_mm:.3f} mm without completing'
                                        +pi_error(error),link=False)
                if now>deadline:raise HardwareError('stage','PI reference move timed out',link=False)
            # FRF? can report the reference before the axis has come to rest; read the position once it is still.
            self.position_mm=self.settled_position(stop,deadline)
            self.lower,self.upper=self.read_limits()
            failed=False
        # HardwareError is an OSError: without this, every error above was re-reported as a serial failure.
        except HardwareError:raise
        except OSError as exc:raise HardwareError('stage','PI serial connection failed: '+str(exc)) from exc
        finally:
            if failed:
                # Stop the axis whatever went wrong (Stop, timeout, controller or link error); it stays unreferenced.
                try:
                    self.send(f'HLT {self.axis}');self.query('ERR?');self.position_mm=self.value('POS?')
                except Exception:pass
        self.referenced=True

    # Position change (mm) still counted as standing still, and how long a reference move may stand still.
    STILL_MM=1e-4
    STALL_S=5.0
    # PI parameter "velocity for reference moves": referencing does not run at VEL.
    REFERENCE_VELOCITY_PARAMETER=0x50

    def reference_timeout(self):
        '''Time for a reference move over the whole travel, at the slower of VEL and the reference velocity. Without a
        readable reference velocity, allow ten minutes rather than risk a timeout halfway.'''
        try:reference_velocity=self.parameter(self.REFERENCE_VELOCITY_PARAMETER)
        except HardwareError:reference_velocity=None
        # Clear an unknown-parameter error before checking the reference command's own ERR?.
        self.query('ERR?')
        travel=max(self.upper-self.lower,1.)
        if reference_velocity is None:return max(600.,self.travel_timeout(travel))
        return 30+1.5*travel/max(min(reference_velocity,self.velocity_mm_s),1e-3)

    # After ON TARGET: how close to the controller's target the axis must come (half an encoder count of the M-414.3PD,
    # 0.5 um: it must sit on the target count itself, not one count short, where the servo is still pulling it in), and
    # how long to wait for it before taking the position as it is.
    SETTLE_MM=2.5e-4
    SETTLE_S=3.0

    def settle_at(self,target,stop):
        '''POS? once the axis is at rest: three readings 50 ms apart within STILL_MM of each other and within SETTLE_MM
        of the target, or, after SETTLE_S, at rest wherever it is (the caller judges how far that is). Every reading goes
        to position_mm, so the display follows the axis while it settles instead of jumping at the end.'''
        def read():
            self.position_mm=self.value('POS?');return self.position_mm
        readings=[read()]
        # A stepper's POS? is the step counter: it is the target once ON TARGET, nothing to wait for.
        if not self.position_sensor:return readings[0]
        deadline=time.monotonic()+self.SETTLE_S
        while True:
            recent=readings[-3:]
            still=len(recent)==3 and max(recent)-min(recent)<=self.STILL_MM
            if still and abs(readings[-1]-target)<=self.SETTLE_MM:return readings[-1]
            if time.monotonic()>deadline and (still or len(readings)>=3):return readings[-1]
            if stop.wait(.05):raise AcquisitionCancelled()
            readings.append(read())

    def commanded_target(self,target):
        '''The target as the controller holds it (MOV?): an encoder controller rounds it to whole counts, and that count
        is where the axis comes to rest. A stepper needs no settling, so it is not asked.'''
        if not self.position_sensor:return target
        try:commanded=self.value('MOV?')
        except HardwareError:return target
        # Anything but a rounding of this target (an odd reply) is ignored rather than waited for.
        return commanded if abs(commanded-target)<=1e-3 else target

    def settled_position(self,stop,deadline):
        '''POS? once three readings 50 ms apart agree.'''
        readings=[self.value('POS?')]
        while len(readings)<3 or max(readings[-3:])-min(readings[-3:])>self.STILL_MM:
            if stop.wait(.05):raise AcquisitionCancelled()
            if time.monotonic()>deadline:raise HardwareError('stage','PI axis did not come to rest after referencing',link=False)
            readings.append(self.value('POS?'))
        return readings[-1]

    def query(self,command):
        # Queries are side-effect free, so one transient USB/serial glitch is retried before the link is declared lost.
        try:return self._query(command)
        except HardwareError as first:
            time.sleep(.1)
            try:return self._query(command)
            except HardwareError:raise first

    def _query(self,command):
        lines=[]
        with self.lock:
            try:
                self.port.write((command+'\n').encode('ascii'))
                for _ in range(32):
                    raw=self.port.readline()
                    if not raw:break
                    lines.append(raw.decode('ascii',errors='strict').strip())
                    if not raw.rstrip(b'\r\n').endswith(b' '):break
            except (OSError,UnicodeError) as exc:raise HardwareError('stage','PI serial connection failed: '+str(exc)) from exc
        if not lines:raise HardwareError('stage','PI controller did not respond; check the COM port and baud rate')
        return '\n'.join(lines)

    def send(self,command):
        '''A command without a reply (MOV, SVO, VEL, FPL, HLT). Never retried: it may already have taken effect.'''
        with self.lock:
            try:self.port.write((command+'\n').encode('ascii'))
            except HardwareError:raise
            except OSError as exc:raise HardwareError('stage','PI serial connection failed: '+str(exc)) from exc

    def value(self,command):
        answer=self.query(command+' '+self.axis)
        try:value=float(answer.rsplit('=',1)[-1].strip())
        except ValueError as exc:raise HardwareError('stage','Unexpected PI response: '+answer) from exc
        if not math.isfinite(value):raise HardwareError('stage','Non-finite PI controller position')
        return value

    def duration(self,target):
        if not self.lower<=target<=self.upper:raise ValueError(f'Stage target exceeds controller travel limits {self.lower}–{self.upper} mm')
        return 0.

    def move_to(self,target,stop):
        if stop.is_set():raise AcquisitionCancelled()
        self.duration(target)
        if not self.value('SVO?') or not self.value('FRF?'):self.referenced=False;raise HardwareError('stage','PI motor/reference state changed; reference the stage before motion',link=False)
        failed=True
        deadline=time.monotonic()+self.travel_timeout(target-self.position_mm)
        try:
            self.send(f'MOV {self.axis} {target:.12g}')
            error=self.query('ERR?')
            if error!='0':raise HardwareError('stage','PI rejected the move; check controller configuration'+pi_error(error),link=False)
            commanded=self.commanded_target(target)
            last=self.position_mm;still_since=time.monotonic()
            while True:
                if stop.is_set():raise AcquisitionCancelled()
                self.position_mm=self.value('POS?')
                now=time.monotonic()
                if abs(self.position_mm-last)>self.STILL_MM:last=self.position_mm;still_since=now
                elif now-still_since>self.STALL_S and not self.value('ONT?'):
                    # Standing still short of the target: a motion error switched the servo off. Say why now
                    # instead of waiting for the timeout.
                    error=self.query('ERR?')
                    raise HardwareError('stage',f'PI move stopped at {self.position_mm:.3f} mm before reaching {target:.3f} mm'+pi_error(error),link=False)
                if self.value('ONT?'):
                    # ONT? can come before the axis is at rest (a servo controller with no settling window reports
                    # it when the motion profile ends, the stage still catching up a few um): wait for it to settle.
                    self.position_mm=self.settle_at(commanded,stop)
                    if abs(self.position_mm-target)>.01:
                        raise HardwareError('stage',f'PI stopped outside the requested position ({self.position_mm:.4f} mm, '
                                            f'target {target:.4f} mm)',link=False)
                    failed=False
                    return
                if time.monotonic()>deadline:raise HardwareError('stage','PI move timed out',link=False)
                stop.wait(.05)
        # HardwareError is an OSError: without this, every error above was re-reported as a serial failure.
        except HardwareError:raise
        except OSError as exc:raise HardwareError('stage','PI serial connection failed: '+str(exc)) from exc
        finally:
            if failed:
                try:
                    self.send(f'HLT {self.axis}')
                    error=self.query('ERR?')
                    # C-663 reports 10 for a deliberate HLT. Consume it here so
                    # a subsequent move is not mistaken for a failed command.
                    if error not in {'0','10'}:raise HardwareError('stage','PI stop reported an error'+pi_error(error),link=False)
                    self.position_mm=self.value('POS?')
                except HardwareError:raise
                except Exception as exc:raise HardwareError('stage','Could not confirm the PI stop: '+str(exc)) from exc

    def close(self):
        if self.port is not None:self.port.close();self.port=None


class PIServoStage(PIStage):
    """C-863.12 / M-414.3PD. POS? reports position from the drive's rotary encoder."""
    controller_model='C-863.12'
    expected_stage_model='M-414.3PD'
    datasheet_max_velocity_mm_s=100.0
    position_source='rotary_encoder'
    position_sensor=True
    reference_command='FRF'
    reference_target='reference switch'
