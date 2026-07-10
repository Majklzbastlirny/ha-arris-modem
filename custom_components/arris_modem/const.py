# /config/custom_components/arris_modem/const.py

DOMAIN = "arris_modem"

# Config keys
CONF_HOST = "host"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_TIMEOUT = "timeout"
CONF_ENABLE_RATES = "enable_rates"

# Defaults
DEFAULT_HOST = "192.168.100.1"
DEFAULT_SCAN_INTERVAL = 60          # seconds
# Observed fetch times on a real Touchstone: median ~1 s, occasionally >5 s.
# 10 s avoids marking everything unavailable on a single slow response.
DEFAULT_TIMEOUT = 10.0              # seconds
DEFAULT_ENABLE_RATES = True

# Modem endpoints
STATUS_PATH = "/cgi-bin/status_cgi"
EVENT_PATH = "/cgi-bin/event_cgi"
VERS_PATH = "/cgi-bin/vers_cgi"

# How often to re-fetch the (nearly static) HW/FW versions page
VERS_REFRESH_SECONDS = 6 * 3600

# Options keys for alarm thresholds (defaults below)
CONF_THR_DS_SNR_DEGRADED = "thr_ds_snr_degraded"
CONF_THR_DS_SNR_CRITICAL = "thr_ds_snr_critical"
CONF_THR_US_PWR_DEGRADED = "thr_us_pwr_degraded"
CONF_THR_US_PWR_CRITICAL = "thr_us_pwr_critical"
CONF_THR_UNCORR_DEGRADED = "thr_uncorr_degraded"
CONF_THR_UNCORR_CRITICAL = "thr_uncorr_critical"

# --- Diagnostics thresholds (defaults) ---
# Downstream SNR thresholds (dB)
THRESH_DS_SNR_DEGRADED = 33.0
THRESH_DS_SNR_CRITICAL = 30.0

# Upstream TX power thresholds (dBmV)
THRESH_US_PWR_DEGRADED = 51.0
THRESH_US_PWR_CRITICAL = 54.0

# Uncorrectables rate thresholds (sum across DS) (1/s)
THRESH_DS_UNCORR_RATE_DEGRADED = 1.0
THRESH_DS_UNCORR_RATE_CRITICAL = 10.0

# Rolling window lengths
WINDOW_RANGING_MINUTES = 15   # for T3/T4 logic
WINDOW_DEGRADED_MINUTES = 3   # require sustained condition for degraded/critical
