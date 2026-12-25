"""Small real resource trees for tests that need registered nodes."""

from app.db.models import Cluster, Pool


def resource_pool(gpu_type="H100", *, name="lab", driver="ssh_docker", cluster_id=None):
    pool = Pool(name=name, gpu_type=gpu_type)
    if cluster_id is None:
        pool.cluster = Cluster(name=name, driver=driver)
    else:
        pool.cluster_id = cluster_id
    return pool
