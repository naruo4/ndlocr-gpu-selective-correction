"""Keep recurring OCR diagnostics out of the terminal after their first warning."""

import re
import runpy
import sys
from pathlib import Path


class PipelineConsole:
    def __init__(self, stream):
        self.stream = stream
        self.seen = set()
        self.announced = set()

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, message):
        warning = self.recurring_warning(message)
        if warning is None:
            return self.stream.write(message)
        if warning not in self.seen:
            self.seen.add(warning)
            return self.stream.write(message)
        if warning not in self.announced:
            self.announced.add(warning)
            self.stream.write(f"[ONNX Runtime] {warning} の繰り返しはOCRログに記録します。\n")
        return len(message)

    @staticmethod
    def recurring_warning(message):
        if not re.match(r"^(?:\x1b\[[0-9;]*m)?\d{4}-\d{2}-\d{2} .*\[W:onnxruntime:", message):
            return None
        if "scatter_nd.h:" in message and "only guarantees to be correct if indices are not duplicated" in message:
            return "ScatterND"
        if ("transformer_memcpy.cc:" in message and "Memcpy nodes are added to the graph" in message
                and "for CUDAExecutionProvider" in message):
            return "CUDA Memcpy"
        return None


if __name__ == "__main__":
    # Keep presentation outside the processing files used to identify checkpoints.
    sys.stdout = PipelineConsole(sys.stdout)
    runpy.run_path(str(Path(__file__).with_name("ndlocr_pipeline.py")), run_name="__main__")
