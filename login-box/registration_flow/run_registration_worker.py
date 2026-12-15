import os
import sys


ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

os.environ["WORKER_MODE"] = "registration"

from clubgg_bot import main_task_worker


if __name__ == "__main__":
    main_task_worker()
