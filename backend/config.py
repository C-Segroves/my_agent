import yaml
import os
from dotenv import load_dotenv

load_dotenv()

def load_config():
    with open("config.yaml") as f:
        cfg = yaml.safe_load(f)
    
    # Override with env vars if present
    cfg['db']['host'] = os.getenv('DB_HOST', cfg['db']['host'])
    cfg['db']['password'] = os.getenv('DB_PASSWORD', cfg['db']['password'])
    # ... add more as needed
    return cfg

CONFIG = load_config()