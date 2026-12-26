from rqark_app.types.cloud import CloudConfig


def set_device(config: CloudConfig, user_id: str) -> CloudConfig:
    config.device = user_id
    return config
