-- The TimescaleDB image installs the extension before running this script.
-- Do not use the database administrator account in the API container.
\getenv app_password TIMESCALE_APP_PASSWORD
CREATE ROLE edge_history LOGIN PASSWORD :'app_password';
CREATE SCHEMA edge_history AUTHORIZATION edge_history;
GRANT CONNECT ON DATABASE edgecloud TO edge_history;
