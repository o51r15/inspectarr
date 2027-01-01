"""Sonarr, Radarr and Lidarr."""


def build_arr_client(app: str, config):
    """The client for one arr app, from the settings."""
    from .lidarr import LidarrClient
    from .radarr import RadarrClient
    from .sonarr import SonarrClient
    clients = {"sonarr": SonarrClient, "radarr": RadarrClient, "lidarr": LidarrClient}
    if app not in clients:
        raise ValueError(f"Unknown arr app: {app!r}")
    settings = getattr(config.arrs, app)
    return clients[app](settings.url, settings.api_key)
