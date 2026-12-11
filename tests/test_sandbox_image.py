from rqark_sandbox.config import DEFAULT_IMAGE, DEFAULT_IMAGE_DIGEST, image_ref

from src import config


def test_the_image_defaults_to_the_sandbox_its_workspaces_run(monkeypatch):
    monkeypatch.delenv('SANDBOX_IMAGE', raising=False)
    monkeypatch.delenv('SANDBOX_IMAGE_DIGEST', raising=False)

    import importlib

    reloaded = importlib.reload(config)

    assert reloaded.SANDBOX_IMAGE == DEFAULT_IMAGE
    assert reloaded.SANDBOX_IMAGE_DIGEST == DEFAULT_IMAGE_DIGEST
    assert reloaded.SANDBOX_IMAGE_REF == image_ref(DEFAULT_IMAGE, DEFAULT_IMAGE_DIGEST)

    monkeypatch.undo()
    importlib.reload(config)


def test_the_digest_pins_the_tag_by_name_at_digest(monkeypatch):
    monkeypatch.setenv('SANDBOX_IMAGE', 'ghcr.io/example/sandbox')
    monkeypatch.setenv('SANDBOX_IMAGE_DIGEST', 'sha256:' + 'a' * 64)

    import importlib

    reloaded = importlib.reload(config)

    assert reloaded.SANDBOX_IMAGE_REF == 'ghcr.io/example/sandbox@sha256:' + 'a' * 64

    monkeypatch.undo()
    importlib.reload(config)


def test_an_empty_digest_leaves_the_tag_alone(monkeypatch):
    monkeypatch.setenv('SANDBOX_IMAGE', 'rqark-sandbox:local')
    monkeypatch.setenv('SANDBOX_IMAGE_DIGEST', '')

    import importlib

    reloaded = importlib.reload(config)

    assert reloaded.SANDBOX_IMAGE_REF == 'rqark-sandbox:local'

    monkeypatch.undo()
    importlib.reload(config)
