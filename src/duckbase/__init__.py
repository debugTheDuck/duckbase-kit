"""duckbase: лёгкая самостоятельная замена Supabase."""

from duckbase.backup import BackupConfig, load_config
from duckbase.client import Client, create_client, from_env
from duckbase.errors import APIError, BackupError, StorageError
from duckbase.migrate import Migration, MigrationError, baseline, discover, migrate
from duckbase.storage import Bucket, BucketInfo, Storage

__version__ = "0.3.0"

__all__ = [
    "APIError",
    "BackupConfig",
    "BackupError",
    "Bucket",
    "BucketInfo",
    "Client",
    "Migration",
    "MigrationError",
    "Storage",
    "StorageError",
    "baseline",
    "create_client",
    "discover",
    "from_env",
    "load_config",
    "migrate",
]
