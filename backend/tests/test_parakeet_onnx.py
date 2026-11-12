"""Provider policy for the ONNX engine - the arm the owner asked to be able to turn RED.

The defect under test is the silent-CPU one: onnxruntime registers
``CUDAExecutionProvider``, fails to dlopen it (here: the installed 1.30.0 wheel
wants CUDA 13 / ``cublasLt64_13.dll``), and the session is created anyway with
``CPUExecutionProvider``. A run that asked for CUDA must REFUSE instead of
reporting success on CPU.

MEASURED on this host (2026-10-27): both this repo's env and Sotto's
``_py311`` env hit exactly that path; see runs/evidence/T-03-parakeet-onnx.txt.

These tests stub ``onnxruntime`` - they are about the decision, not the model, so
they run in milliseconds and do not need a GPU.
"""
import sys
import types

import pytest

from services import parakeet_onnx as po


class _StubSession:
    def __init__(self, providers, reports):
        self._providers = list(providers)
        self._reports = list(reports)
        self.calls = 0

    def get_providers(self):
        got = self._reports[min(self.calls, len(self._reports) - 1)]
        self.calls += 1
        return list(got)


def _install_stub(monkeypatch, *, available, probe_reports, raises=None):
    """Replace onnxruntime with the smallest possible stand-in."""
    sessions = []

    class _Options:
        log_severity_level = 0
        intra_op_num_threads = 0

    def _factory(path, options=None, providers=None):
        session = _StubSession(providers or [], probe_reports)
        sessions.append(session)
        if raises:
            raise raises
        return session

    stub = types.SimpleNamespace(
        get_available_providers=lambda: list(available),
        SessionOptions=_Options,
        InferenceSession=_factory,
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", stub)
    return sessions


@pytest.fixture()
def probe_graph(tmp_path):
    graph = tmp_path / "vad-model.onnx"
    graph.write_bytes(b"stub")
    return graph


def test_explicit_cuda_refuses_when_the_probe_gets_cpu(monkeypatch, probe_graph):
    """THE ARM: an explicit CUDA request must raise, never fall back."""
    _install_stub(monkeypatch,
                  available=["CUDAExecutionProvider", "CPUExecutionProvider"],
                  probe_reports=[["CPUExecutionProvider"]])
    with pytest.raises(po.ProviderUnavailable):
        po.resolve_providers("cuda", probe_model=probe_graph)


def test_explicit_cuda_refuses_when_the_probe_raises(monkeypatch, probe_graph):
    _install_stub(monkeypatch,
                  available=["CUDAExecutionProvider", "CPUExecutionProvider"],
                  probe_reports=[["CPUExecutionProvider"]],
                  raises=RuntimeError("Error loading onnxruntime_providers_cuda.dll"))
    with pytest.raises(po.ProviderUnavailable):
        po.resolve_providers("cuda", probe_model=probe_graph)


def test_explicit_cuda_passes_when_the_probe_reports_cuda(monkeypatch, probe_graph):
    _install_stub(monkeypatch,
                  available=["CUDAExecutionProvider", "CPUExecutionProvider"],
                  probe_reports=[["CUDAExecutionProvider", "CPUExecutionProvider"]])
    plan = po.resolve_providers("cuda", probe_model=probe_graph)
    assert plan.providers[0] == po.CUDA
    assert plan.explicit is True
    assert plan.note == "cuda-probe-ok"


def test_auto_falls_back_to_cpu_with_a_note(monkeypatch, probe_graph):
    _install_stub(monkeypatch,
                  available=["CUDAExecutionProvider", "CPUExecutionProvider"],
                  probe_reports=[["CPUExecutionProvider"]])
    plan = po.resolve_providers("auto", probe_model=probe_graph)
    assert plan.providers == [po.CPU]
    assert plan.explicit is False
    assert plan.note.startswith("cuda-unavailable")


def test_cpu_pin_never_probes_cuda(monkeypatch, probe_graph):
    sessions = _install_stub(monkeypatch,
                             available=["CUDAExecutionProvider", "CPUExecutionProvider"],
                             probe_reports=[["CUDAExecutionProvider"]])
    plan = po.resolve_providers("cpu", probe_model=probe_graph)
    assert plan.providers == [po.CPU]
    assert plan.explicit is True
    assert plan.note == "cpu-pinned"
    assert sessions == [], "a CPU pin must not create a probe session at all"


def test_unregistered_provider_refuses(monkeypatch, probe_graph):
    _install_stub(monkeypatch, available=["CPUExecutionProvider"],
                  probe_reports=[["CPUExecutionProvider"]])
    with pytest.raises(po.ProviderUnavailable):
        po.resolve_providers("cuda", probe_model=probe_graph)


def test_model_dir_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("VODRIP_PARAKEET_ONNX_DIR", str(tmp_path))
    assert po.model_dir_path() == tmp_path
    assert po.model_present(tmp_path) is False
    for name in po.MODEL_FILES:
        (tmp_path / name).write_bytes(b"x")
    assert po.model_present(tmp_path) is True
