"""Bound local speech inference to the CPU budget shared with Whisper."""
import onnxruntime as ort


def cpu_session_options(threads=1):
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    # Independent VAD and TTS pools otherwise spin while idle and starve STT.
    options.add_session_config_entry('session.intra_op.allow_spinning', '0')
    options.add_session_config_entry('session.inter_op.allow_spinning', '0')
    return options
