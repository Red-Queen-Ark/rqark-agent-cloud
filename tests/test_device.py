from rqark_app.types.cloud import CloudConfig

from src.utils.device import set_device


def test_set_device_names_the_users_own_id_as_the_device():
    config = CloudConfig(url='https://cloud.test', api_key='token')

    set_device(config, 'user-1')

    assert config.device == 'user-1'
