"""Native PI USB transport through PI's official PIPython/GCS2 library."""
from .hardware import HardwareError
from .registry import PI_STAGE_MODELS


def pi_device(model, dll_path=''):
    try:
        from pipython import GCSDevice
        return GCSDevice(model,gcsdll=dll_path)
    except Exception as exc:
        raise ValueError('PI USB requires PIPython, the PI USB driver and 64-bit PI GCS2 DLL. Install PI Software Suite or select its GCS2 DLL. '+str(exc)) from exc


def usb_choices(dll_path='', driver=''):
    if driver and driver not in PI_STAGE_MODELS:
        raise ValueError('Choose a supported PI stage driver')
    devices, errors = [], []
    for driver_id, model in PI_STAGE_MODELS.items():
        if driver and driver_id != driver:
            continue
        try:
            device = pi_device(model, dll_path)
            try:
                # USB descriptions can omit the revision suffix. Check *IDN? after opening.
                descriptions = device.EnumerateUSB(model.split('.')[0])
            finally:
                device.CloseConnection()
        except Exception as exc:
            errors.append(exc)
            continue
        devices.extend(dict(id=desc, label=desc, driver=driver_id) for desc in descriptions if desc)
    if not devices and errors:
        raise errors[0]
    return dict(devices=devices)


class PIUSB:
    """Byte-stream facade for the shared PI GCS2 command adapter."""
    def __init__(self, config, model):
        self.device=pi_device(model, config.get('pi_dll',''));self.lines=[]
        try:
            description=config.get('usb_device','').strip()
            if not description:raise ValueError(f'Find and select a {model} USB device first')
            self.device.ConnectUSB(description)
        except Exception:self.close();raise

    def write(self,data):
        command=data.decode('ascii').strip()
        try:
            if command.split()[0].endswith('?'):
                answer=self.device.ReadGCSCommand(command)
                self.lines=[line.encode('ascii')+b'\n' for line in answer.splitlines()]
                if len(self.lines)>1:
                    self.lines=[line.rstrip(b'\r\n')+b' \n' if i<len(self.lines)-1 else line for i,line in enumerate(self.lines)]
            else:self.device.GcsCommandset(command)
            return len(data)
        except Exception as exc:raise HardwareError('stage','PI USB communication failed: '+str(exc)) from exc

    def readline(self):return self.lines.pop(0) if self.lines else b''

    def close(self):self.device.CloseConnection()
