"""
Find out why the program cannot see the Thorlabs PM16 power meter.

Run on the lab PC with the meter plugged in and the Thorlabs software CLOSED:

    python diagnose_powermeter.py

It changes nothing on the meter. It reports:
  1. the Python packages each way of connecting needs
  2. what Windows says about the meter (and which driver it is using)
  3. what NI-VISA can see
  4. what pyvisa-py (the new microscope's way) can see
  5. what raw USB (pyusb) can see
  6. whether Thorlabs' own power meter DLLs are installed
"""
import glob
import importlib
import os
import subprocess

THORLABS_VID = 0x1313


def section(title):
    print("\n" + "=" * 70 + f"\n{title}\n" + "=" * 70)


def try_idn(rm, res):
    try:
        inst = rm.open_resource(res)
        inst.timeout = 2000
        idn = inst.query("*IDN?").strip()
        inst.close()
        return idn
    except Exception as e:
        return f"<could not query: {type(e).__name__}: {e}>"


section("1. Python packages")
for mod in ("pyvisa", "pyvisa_py", "usb", "libusb_package"):
    try:
        m = importlib.import_module(mod)
        print(f"  {mod:<15} installed  {getattr(m, '__version__', '')}")
    except Exception as e:
        print(f"  {mod:<15} MISSING    ({type(e).__name__})")

section("2. Windows: Thorlabs USB devices and their drivers")
ps = ("Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like '*VID_1313*' } | "
      "Format-Table -AutoSize Status, Class, FriendlyName, InstanceId | Out-String -Width 200")
try:
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                         capture_output=True, text=True, timeout=30).stdout.strip()
    print(out or "  No Thorlabs (VID 1313) USB device is present.")
except Exception as e:
    print(f"  could not ask Windows: {e}")

section("3. NI-VISA (default pyvisa backend)")
try:
    import pyvisa
    rm = pyvisa.ResourceManager()
    print(f"  backend: {rm.visalib}")
    res = rm.list_resources("?*::INSTR")
    print(f"  all instruments: {res or 'none'}")
    for r in res:
        if r.upper().startswith("USB"):
            print(f"  {r} -> {try_idn(rm, r)}")
except Exception as e:
    print(f"  NI-VISA not usable: {type(e).__name__}: {e}")

section("4. pyvisa-py ('@py', what the new microscope uses)")
try:
    import pyvisa
    rm = pyvisa.ResourceManager("@py")
    res = rm.list_resources("USB?*::INSTR")
    print(f"  USB instruments: {res or 'none'}")
    for r in res:
        print(f"  {r} -> {try_idn(rm, r)}")
except Exception as e:
    print(f"  pyvisa-py not usable: {type(e).__name__}: {e}")

section("5. Raw USB (pyusb)")
try:
    import usb.core
    backend = None
    try:
        import libusb_package
        backend = libusb_package.get_libusb1_backend()
    except Exception:
        pass
    devs = list(usb.core.find(find_all=True, idVendor=THORLABS_VID, backend=backend))
    if not devs:
        print("  no Thorlabs device seen (or no libusb backend available)")
    for d in devs:
        print(f"  VID 0x{d.idVendor:04X}  PID 0x{d.idProduct:04X}")
except Exception as e:
    print(f"  pyusb not usable: {type(e).__name__}: {e}")

section("6. Thorlabs power meter DLLs")
pats = [r"C:\Program Files\IVI Foundation\VISA\Win64\Bin\TLPM*.dll",
        r"C:\Program Files (x86)\IVI Foundation\VISA\WinNT\Bin\TLPM*.dll",
        r"C:\Program Files\Thorlabs\**\TLPM*.dll"]
found = sorted({p for pat in pats for p in glob.glob(pat, recursive=True)})
print("\n".join(f"  {p}" for p in found) or "  none found")

print("\nCopy everything above and send it back.")
