"""Apply a bounded ONNX thread pool to the pinned upstream Silero adapter."""
from pathlib import Path


def adapt(original):
    replacements = {
        'import onnxruntime as ort\n':
            'import onnxruntime as ort\nfrom joinly.services.ort_threads import cpu_session_options\n',
        'options = ort.SessionOptions()': 'options = cpu_session_options(1)',
    }
    for old, new in replacements.items():
        if original.count(old) != 1:
            raise ValueError('Upstream Silero changed; review: ' + old)
        original = original.replace(old, new)
    return original


if __name__ == '__main__':
    path = Path('/app/.venv/lib/python3.12/site-packages/joinly/services/vad/silero.py')
    path.write_text(adapt(path.read_text()))
