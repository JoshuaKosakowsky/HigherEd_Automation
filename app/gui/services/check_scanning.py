"""Open the interactive check queue through the ordinary authorized workflow runner."""

from importlib import import_module
from pathlib import Path
import subprocess
import sys

from app.gui.models import WorkflowContext, WorkflowResult
from app.gui.services.process import python_module_launch
from shared.mines_paths import get_papercut_scan_directory
from shared.workflow_errors import WorkflowUserError


def recycle_scans(paths: list[Path]) -> list[Path]:
    """Submit one Windows shell operation and return any paths still present."""
    if not paths:
        return []
    if sys.platform != "win32":
        from PySide6.QtCore import QFile

        return [path for path in paths if not QFile.moveToTrash(str(path))[0]]

    try:
        _recycle_windows_batch(paths)
    except OSError:
        # The shell can complete a subset before returning an error.
        pass
    remaining = []
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            # An inaccessible path cannot be counted as a verified success.
            pass
        remaining.append(path)
    return remaining


def _recycle_windows_batch(paths: list[Path]) -> None:
    """Queue all scans in IFileOperation before a single PerformOperations call."""
    from ctypes import HRESULT, WINFUNCTYPE, OleDLL, WinDLL, byref, c_ulong, c_void_p
    from uuid import UUID

    # COM interface IDs and method slots from the Windows SDK's ShObjIdl_core.h.
    file_operation_class = UUID("3ad05575-8857-4850-9277-11b85bdb8e09").bytes_le
    file_operation_interface = UUID("947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8").bytes_le
    shell_item_interface = UUID("43826d1e-e718-42ee-bc55-a1e261c37bfe").bytes_le
    release = WINFUNCTYPE(c_ulong)(2, "Release")
    set_flags = WINFUNCTYPE(HRESULT, c_ulong)(5, "SetOperationFlags")
    delete_item = WINFUNCTYPE(HRESULT, c_void_p, c_void_p)(18, "DeleteItem")
    perform = WINFUNCTYPE(HRESULT)(21, "PerformOperations")
    # FOFX_RECYCLEONDELETE, FOF_ALLOWUNDO, FOF_NO_CONNECTED_ELEMENTS, FOF_NO_UI.
    flags = 0x00080000 | 0x0040 | 0x2000 | 0x0614
    ole = OleDLL("ole32")
    uninitialize = WinDLL("ole32").CoUninitialize
    uninitialize.restype = None
    shell = OleDLL("shell32")
    operation = c_void_p()
    ole.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
    try:
        ole.CoCreateInstance(file_operation_class, None, 1, file_operation_interface, byref(operation))
        set_flags(operation, flags)
        for path in paths:
            item = c_void_p()
            try:
                shell.SHCreateItemFromParsingName(str(path), None, shell_item_interface, byref(item))
                delete_item(operation, item, None)
            except OSError:
                continue
            finally:
                if item:
                    release(item)
        perform(operation)
    finally:
        if operation:
            release(operation)
        uninitialize()


def start_check_scan_process(module: str) -> subprocess.Popen:
    """Start a review or support process without a Windows console."""
    command, environment = python_module_launch(module)
    return subprocess.Popen(
        command,
        cwd=Path(__file__).resolve().parents[3],
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def run_check_scanning(context: WorkflowContext) -> WorkflowResult:
    if not get_papercut_scan_directory().is_dir():
        raise ValueError("Sync Apps / Scans for PaperCut MF in business OneDrive and reopen Check Scan Review.")
    try:
        # Intake imports the PDF renderer. Verify the OCR runtime before
        # starting the watcher, which would otherwise load it on the first scan.
        intake = import_module("workflows.check_scanning.intake")
        import_module("rapidocr")
        import_module("onnxruntime")
    except (ImportError, OSError) as error:
        raise WorkflowUserError(
            "Check Scan Review could not load its PDF or OCR components. "
            "Close the app, run setup.ps1 from the updated repository, then reopen the app."
        ) from error
    intake.queue_path()
    context.progress.report("Reviewing PaperCut scans in the check queue")
    with start_check_scan_process("app.gui.pages.check_scans") as process:
        code = process.wait()
    return WorkflowResult(code == 0, "Check Scan Review closed." if code == 0
                          else "Check Scan Review could not run. Verify setup and local OneDrive access.")
