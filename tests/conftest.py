"""Test environment: no database, no Metabase, no model provider.

Variables are set to empty strings (not removed) so a developer's local .env
can never point a test run at real services: load_dotenv does not override a
variable that is already set.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["SECRET_KEY"] = "test-only-secret-key-0123456789-abcdefghijklmnopqrstuvwxyz"
os.environ["ALLOWED_HOSTS"] = "testserver,localhost"
os.environ["APP_DEBUG"] = "false"
for name in ("SUPABASE_DB_HOST", "SUPABASE_DB_PASSWORD", "METABASE_URL", "METABASE_API_KEY",
             "METABASE_DATABASE_ID", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "SERVICE_API_TOKEN",
             "ADMIN_USERNAME", "ADMIN_PASSWORD", "RH_USERNAME", "RH_PASSWORD",
             "CL_USERNAME", "CL_PASSWORD", "TESTER_USERNAME", "TESTER_PASSWORD"):
    os.environ[name] = ""
os.environ["SCHEMA_RAG"] = "false"
os.environ["KNOWLEDGE_RAG"] = "false"
