"""JupyterLab and Jupyter Server discovery."""


def _jupyter_labextension_paths():
    return [{"src": "labextension", "dest": "jupyterlab-colab"}]


def _jupyter_server_extension_points():
    from .server import ColabExtensionApp
    return [{"module": __name__, "app": ColabExtensionApp}]


def _load_jupyter_server_extension(serverapp):
    from .server import install
    install(serverapp)
