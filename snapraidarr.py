"""SnapRaidarr - SnapRaidarr Automation Script.

Automates SnapRAID operations with configurable safety checks and notifications.
Designed for integration with *arr applications (Radarr, Sonarr, etc.)
"""

import argparse
import configparser
import errno
import fcntl
import logging
import logging.handlers
import os
import re
import smtplib
import subprocess
import sys
import tempfile
from datetime import datetime
from datetime import timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import requests

# Constants
HTTP_OK = 200
EAGAIN_ERROR = errno.EAGAIN
EWOULDBLOCK_ERROR = errno.EWOULDBLOCK


class SnapRAIDError(Exception):
    """Base exception for SnapRAID operations."""


class SnapRAIDLockError(SnapRAIDError):
    """Exception raised when unable to acquire lock."""


class SnapRAIDConfigError(SnapRAIDError):
    """Exception raised for configuration errors."""


class SnapRAIDOperationError(SnapRAIDError):
    """Exception raised when SnapRAID operations fail."""


class SnapRaidarr:
    """Main class for SnapRaidarr automation."""

    def __init__(self, config_file: str) -> None:
        """Initialize SnapRaidarr with configuration file."""
        self.config_file = config_file
        self.config = configparser.ConfigParser()
        self.logger = None
        self.start_time = datetime.now()
        self.lock_file = None
        self.lock_fd = None

        # Load configuration
        self._load_config()
        self._setup_logging()

        # Set up lock file path
        lock_dir = self.config.get(
            "general", "lock_directory", fallback=tempfile.gettempdir()
        )
        self.lock_file = Path(lock_dir, "snapraidarr.lock")

    def _load_config(self) -> None:
        """Load configuration from file."""
        if not Path(self.config_file).exists():
            self._create_default_config()

        self.config.read(self.config_file)

        # Validate required sections
        required_sections = [
            "general",
            "snapraid",
            "safety",
            "logging",
            "email",
            "webhooks",
        ]
        for section in required_sections:
            if not self.config.has_section(section):
                msg = f"Missing required configuration section: {section}"
                raise ValueError(msg)

    def _create_default_config(self) -> None:
        """Create a default configuration file."""
        config = configparser.ConfigParser()

        config["general"] = {
            "lock_directory": tempfile.gettempdir(),
            "max_runtime_hours": "12",
        }

        config["snapraid"] = {
            "executable": "/usr/local/bin/snapraid",
            "config_file": "/etc/snapraid.conf",
            "run_scrub": "true",
            "scrub_percentage": "5",
            "scrub_age": "10",
        }

        config["safety"] = {"max_deleted_files": "50", "max_deleted_percentage": "5.0"}

        config["logging"] = {
            "log_file": "/var/log/snapraidarr.log",
            "log_level": "INFO",
            "max_log_size_mb": "10",
            "backup_count": "5",
        }

        config["email"] = {
            "enabled": "false",
            "smtp_server": "smtp.gmail.com",
            "smtp_port": "587",
            "use_tls": "true",
            "username": "",
            "password": "",
            "from_email": "",
            "to_email": "",
            "send_on_success": "true",
            "send_on_failure": "true",
        }

        config["webhooks"] = {"enabled": "false", "timeout": "30"}

        # Example webhook URLs (comma-separated for multiple URLs)
        config.set(
            "webhooks",
            "pre_run_urls",
            "http://localhost:7878/api/v3/system/shutdown?apikey=RADARR_API_KEY,"
            "http://localhost:8989/api/v3/system/shutdown?apikey=SONARR_API_KEY,"
            "https://hc-ping.com/YOUR_HEALTHCHECKS_UUID/start",
        )

        config.set(
            "webhooks",
            "post_run_success_urls",
            "http://localhost:7878/api/v3/system/restart?apikey=RADARR_API_KEY,"
            "http://localhost:8989/api/v3/system/restart?apikey=SONARR_API_KEY,"
            "https://hc-ping.com/YOUR_HEALTHCHECKS_UUID",
        )

        config.set(
            "webhooks",
            "post_run_fail_urls",
            "http://localhost:7878/api/v3/system/restart?apikey=RADARR_API_KEY,"
            "http://localhost:8989/api/v3/system/restart?apikey=SONARR_API_KEY,"
            "https://hc-ping.com/YOUR_HEALTHCHECKS_UUID/fail",
        )

        with Path(self.config_file).open("w") as f:
            config.write(f)

        logger = logging.getLogger("snapraidarr")
        logger.info("Created default configuration file: %s", self.config_file)
        logger.info("Please edit the configuration file and run again.")
        sys.exit(0)

    def _setup_logging(self) -> None:
        """Set up rotating log file."""
        log_file = self.config.get("logging", "log_file")
        log_level = self.config.get("logging", "log_level", fallback="INFO")
        max_size_mb = self.config.getint("logging", "max_log_size_mb", fallback=10)
        backup_count = self.config.getint("logging", "backup_count", fallback=5)

        # Create log directory if it doesn't exist
        Path(log_file).parent.mkdir(exist_ok=True, parents=True)

        # Setup logger
        self.logger = logging.getLogger("snapraidarr")
        self.logger.setLevel(getattr(logging, log_level.upper()))

        # Create rotating file handler
        handler = logging.handlers.RotatingFileHandler(
            log_file, maxBytes=max_size_mb * 1024 * 1024, backupCount=backup_count
        )

        # Create formatter
        formatter = logging.Formatter(
            "%(asctime)s - %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
        )
        handler.setFormatter(formatter)

        # Add handler to logger
        self.logger.addHandler(handler)

        # Also log to console
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        self.logger.addHandler(console_handler)

    def _run_command(
        self, command: list[str], *, capture_output: bool = True
    ) -> tuple[bool, str, str]:
        """Run a command and return success status and output."""
        try:
            self.logger.info("Running command: %s", " ".join(command))

            # subprocess.run with trusted input is acceptable in this context
            result = subprocess.run(  # noqa: S603
                command,
                check=False,
                capture_output=capture_output,
                text=True,
                timeout=3600,  # 1 hour timeout
            )

            success = result.returncode == 0
            stdout = result.stdout if capture_output else ""
            stderr = result.stderr if capture_output else ""

            if success:
                return success, stdout, stderr

            self.logger.error("Command failed with return code %s", result.returncode)
            if stderr:
                self.logger.error("Error output: %s", stderr)

        except subprocess.TimeoutExpired:
            self.logger.exception("Command timed out")
            return False, "", "Command timed out"
        except subprocess.SubprocessError as e:
            self.logger.exception("Error running command")
            return False, "", str(e)

        return success, stdout, stderr

    def _call_webhooks(self, urls_config_key: str, data: dict | None = None) -> bool:
        """Call multiple webhook URLs from configuration."""
        if not self.config.getboolean("webhooks", "enabled", fallback=False):
            return True

        urls_string = self.config.get("webhooks", urls_config_key, fallback="")
        if not urls_string.strip():
            return True

        # Split URLs by comma and strip whitespace
        urls = [url.strip() for url in urls_string.split(",") if url.strip()]

        if not urls:
            return True

        self.logger.info("Calling %s webhook(s) for %s", len(urls), urls_config_key)

        overall_success = True
        timeout = self.config.getint("webhooks", "timeout", fallback=30)

        for i, url in enumerate(urls, 1):
            try:
                self.logger.info("Calling webhook %s/%s: %s", i, len(urls), url)

                if data:
                    response = requests.post(url, json=data, timeout=timeout)
                else:
                    response = requests.get(url, timeout=timeout)

                if response.status_code == HTTP_OK:
                    self.logger.info("Webhook %s successful: %s", i, url)
                else:
                    self.logger.warning(
                        "Webhook %s failed: %s (status: %s)",
                        i,
                        url,
                        response.status_code,
                    )
                    overall_success = False

            except requests.RequestException:
                self.logger.exception("Error calling webhook %s (%s)", i, url)
                overall_success = False

        return overall_success

    def _acquire_lock(self) -> bool:
        """Acquire an exclusive lock to prevent concurrent runs."""
        try:
            # Create lock directory if it doesn't exist
            lock_dir = self.lock_file.parent
            lock_dir.mkdir(exist_ok=True, parents=True)

            # Open lock file
            self.lock_fd = os.open(
                self.lock_file, os.O_CREAT | os.O_WRONLY | os.O_TRUNC
            )

            # Try to acquire exclusive lock (non-blocking)
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            # Write PID and timestamp to lock file
            lock_info = f"PID: {os.getpid()}\nStarted: {self.start_time.isoformat()}\n"
            os.write(self.lock_fd, lock_info.encode())
            os.fsync(self.lock_fd)

        except OSError as e:
            if e.errno in {EAGAIN_ERROR, EWOULDBLOCK_ERROR}:  # EAGAIN or EWOULDBLOCK
                # Lock is held by another process
                try:
                    with self.lock_file.open() as f:
                        existing_lock = f.read().strip()
                    self.logger.warning(
                        "Another instance is already running. Lock info:\n%s",
                        existing_lock,
                    )
                except OSError:
                    self.logger.warning("Another instance is already running")
            else:
                self.logger.exception("Error acquiring lock")
            return False
        else:
            self.logger.info("Lock acquired: %s", self.lock_file)
            return True

    def _release_lock(self) -> None:
        """Release the exclusive lock."""
        if self.lock_fd is not None:
            try:
                fcntl.flock(self.lock_fd, fcntl.LOCK_UN)
                os.close(self.lock_fd)
                self.lock_file.unlink()
                self.logger.info("Lock released")
            except OSError:
                self.logger.exception("Error releasing lock")
            finally:
                self.lock_fd = None

    def _check_stale_lock(self) -> bool:
        """Check if an existing lock file is stale and remove if necessary."""
        if not self.lock_file.exists():
            return True

        try:
            # Try to read the lock file
            with self.lock_file.open() as f:
                lock_content = f.read()

            # Extract PID if present
            pid_match = re.search(r"PID: (\d+)", lock_content)
            if pid_match:
                pid = int(pid_match.group(1))

                # Check if process is still running
                try:
                    os.kill(pid, 0)  # Signal 0 checks if process exists
                    # Process exists, lock is valid
                except OSError:
                    # Process doesn't exist, remove stale lock
                    self.logger.warning(
                        "Removing stale lock file (PID %s not found)", pid
                    )
                    self.lock_file.unlink()
                    return True
                else:
                    return False

            # Extract timestamp and check age
            time_match = re.search(r"Started: ([^\n]+)", lock_content)
            if time_match:
                try:
                    lock_time = datetime.fromisoformat(time_match.group(1))
                    max_runtime_hours = self.config.getfloat(
                        "general", "max_runtime_hours", fallback=12
                    )
                    max_age = max_runtime_hours * 3600  # Convert to seconds

                    age_seconds = (datetime.now() - lock_time).total_seconds()
                    if age_seconds > max_age:
                        self.logger.warning(
                            "Removing stale lock file (age: %.1f hours)",
                            age_seconds / 3600,
                        )
                        self.lock_file.unlink()
                        return True
                except ValueError as e:
                    self.logger.warning("Error parsing lock timestamp: %s", e)

        except OSError:
            self.logger.exception("Error checking stale lock")
            return False

        return False

    def _parse_diff_output(self, diff_output: str) -> tuple[int, int, int]:
        """Parse snapraid diff output to extract file counts."""
        added = updated = deleted = 0

        for line in diff_output.split("\n"):
            stripped_line = line.strip()

            if "files added" in stripped_line:
                match = re.search(r"(\d+)\s+files added", stripped_line)
                if match:
                    added = int(match.group(1))

            elif "files updated" in stripped_line:
                match = re.search(r"(\d+)\s+files updated", stripped_line)
                if match:
                    updated = int(match.group(1))

            elif "files removed" in stripped_line:
                match = re.search(r"(\d+)\s+files removed", stripped_line)
                if match:
                    deleted = int(match.group(1))

        return added, updated, deleted

    def _check_deletion_threshold(
        self, deleted_count: int, total_files: int | None = None
    ) -> bool:
        """Check if deleted files exceed safety thresholds."""
        max_deleted = self.config.getint("safety", "max_deleted_files", fallback=50)
        max_deleted_pct = self.config.getfloat(
            "safety", "max_deleted_percentage", fallback=5.0
        )

        if deleted_count > max_deleted:
            self.logger.error(
                "Deleted files (%s) exceeds maximum threshold (%s)",
                deleted_count,
                max_deleted,
            )
            return False

        if total_files and total_files > 0:
            deleted_percentage = (deleted_count / total_files) * 100
            if deleted_percentage > max_deleted_pct:
                self.logger.error(
                    "Deleted files percentage (%.2f%%) exceeds threshold (%.1f%%)",
                    deleted_percentage,
                    max_deleted_pct,
                )
                return False

        return True

    def _run_diff(self) -> tuple[bool, int, int, int]:
        """Run snapraid diff and return results."""
        snapraid_exe = self.config.get("snapraid", "executable")
        config_file = self.config.get("snapraid", "config_file")

        command = [snapraid_exe, "-c", config_file, "diff"]
        success, stdout, stderr = self._run_command(command)

        if not success:
            self.logger.error("SnapRAID diff failed")
            return False, 0, 0, 0

        added, updated, deleted = self._parse_diff_output(stdout)
        self.logger.info(
            "Diff results - Added: %s, Updated: %s, Deleted: %s",
            added,
            updated,
            deleted,
        )

        return True, added, updated, deleted

    def _run_sync(self) -> bool:
        """Run snapraid sync."""
        snapraid_exe = self.config.get("snapraid", "executable")
        config_file = self.config.get("snapraid", "config_file")

        command = [snapraid_exe, "-c", config_file, "sync"]
        success, stdout, stderr = self._run_command(command, capture_output=False)

        if success:
            self.logger.info("SnapRAID sync completed successfully")
        else:
            self.logger.error("SnapRAID sync failed")

        return success

    def _run_scrub(self) -> bool:
        """Run snapraid scrub."""
        snapraid_exe = self.config.get("snapraid", "executable")
        config_file = self.config.get("snapraid", "config_file")
        scrub_percentage = self.config.get("snapraid", "scrub_percentage", fallback="5")
        scrub_age = self.config.get("snapraid", "scrub_age", fallback="10")

        command = [
            snapraid_exe,
            "-c",
            config_file,
            "scrub",
            "-p",
            scrub_percentage,
            "-o",
            scrub_age,
        ]

        success, stdout, stderr = self._run_command(command, capture_output=False)

        if success:
            self.logger.info("SnapRAID scrub completed successfully")
        else:
            self.logger.error("SnapRAID scrub failed")

        return success

    def _send_email(self, subject: str, body: str, *, is_failure: bool = False) -> None:
        """Send notification email."""
        if not self.config.getboolean("email", "enabled", fallback=False):
            return

        send_on_success = self.config.getboolean(
            "email", "send_on_success", fallback=True
        )
        send_on_failure = self.config.getboolean(
            "email", "send_on_failure", fallback=True
        )

        if is_failure and not send_on_failure:
            return
        if not is_failure and not send_on_success:
            return

        try:
            smtp_server = self.config.get("email", "smtp_server")
            smtp_port = self.config.getint("email", "smtp_port", fallback=587)
            use_tls = self.config.getboolean("email", "use_tls", fallback=True)
            username = self.config.get("email", "username")
            password = self.config.get("email", "password")
            from_email = self.config.get("email", "from_email")
            to_email = self.config.get("email", "to_email")

            msg = MIMEMultipart()
            msg["From"] = from_email
            msg["To"] = to_email
            msg["Subject"] = subject

            msg.attach(MIMEText(body, "plain"))

            server = smtplib.SMTP(smtp_server, smtp_port)
            if use_tls:
                server.starttls()

            server.login(username, password)
            server.send_message(msg)
            server.quit()

            self.logger.info("Email notification sent successfully")

        except (smtplib.SMTPException, OSError):
            self.logger.exception("Failed to send email")

    def _execute_snapraid_operations(self) -> tuple[bool, dict]:
        """Execute the core SnapRAID operations."""
        results = {
            "steps_completed": [],
            "errors": [],
        }

        # Run diff
        self.logger.info("Running SnapRAID diff")
        diff_success, added, updated, deleted = self._run_diff()

        if not diff_success:
            results["errors"].append("Diff operation failed")
            raise SnapRAIDOperationError("Diff operation failed")

        results["steps_completed"].append("diff")
        results["diff_results"] = {
            "added": added,
            "updated": updated,
            "deleted": deleted,
        }

        # Check deletion threshold
        if not self._check_deletion_threshold(deleted):
            error_msg = f"Deletion threshold exceeded: {deleted} files"
            results["errors"].append(f"Too many files deleted ({deleted})")
            raise SnapRAIDOperationError(error_msg)

        # Run sync
        self.logger.info("Running SnapRAID sync")
        sync_success = self._run_sync()

        if not sync_success:
            results["errors"].append("Sync operation failed")
            raise SnapRAIDOperationError("Sync operation failed")

        results["steps_completed"].append("sync")

        # Run scrub if enabled
        if self.config.getboolean("snapraid", "run_scrub", fallback=True):
            self.logger.info("Running SnapRAID scrub")
            scrub_success = self._run_scrub()

            if scrub_success:
                results["steps_completed"].append("scrub")
            else:
                results["errors"].append("Scrub operation failed")
                return False, results

        return True, results

    def run(self) -> bool:
        """Execute main SnapRAID automation workflow."""
        self.logger.info("Starting SnapRaidarr automation")

        # Check for stale locks first
        self._check_stale_lock()

        # Try to acquire lock
        if not self._acquire_lock():
            self.logger.error(
                "Could not acquire lock - another instance may be running"
            )
            return False

        overall_success = True
        results = {
            "start_time": self.start_time.isoformat(),
            "steps_completed": [],
            "errors": [],
        }

        try:
            # Call pre-run webhooks
            self.logger.info("Calling pre-run webhooks")
            self._call_webhooks(
                "pre_run_urls",
                {"action": "pre_run", "timestamp": self.start_time.isoformat()},
            )

            # Execute SnapRAID operations
            overall_success, results = self._execute_snapraid_operations()

        except SnapRAIDOperationError:
            self.logger.exception("SnapRAID automation failed")
            overall_success = False

        finally:
            # Call post-run webhooks based on success/failure
            webhook_data = {
                "action": "post_run",
                "timestamp": datetime.now().isoformat(),
                "success": overall_success,
                "results": results,
            }

            if overall_success:
                self.logger.info("Calling post-run success webhooks")
                self._call_webhooks("post_run_success_urls", webhook_data)
            else:
                self.logger.info("Calling post-run failure webhooks")
                self._call_webhooks("post_run_fail_urls", webhook_data)

            # Calculate runtime
            end_time = datetime.now()
            runtime = end_time - self.start_time
            results["end_time"] = end_time.isoformat()
            results["runtime"] = str(runtime)

            # Send notification email
            self._send_notification_email(
                overall_success=overall_success,
                results=results,
                end_time=end_time,
                runtime=runtime,
            )

            # Always release the lock
            self._release_lock()

        return overall_success

    def _send_notification_email(
        self,
        *,
        overall_success: bool,
        results: dict,
        end_time: datetime,
        runtime: timedelta,
    ) -> None:
        """Send notification email based on success/failure."""
        if overall_success:
            subject = "SnapRaidarr - Success"
            body = f"""SnapRaidarr automation completed successfully.

                Start time: {self.start_time}
                End time: {end_time}
                Runtime: {runtime}

                Steps completed: {", ".join(results["steps_completed"])}

                Diff results:
                - Added: {results.get("diff_results", {}).get("added", "N/A")}
                - Updated: {results.get("diff_results", {}).get("updated", "N/A")}
                - Deleted: {results.get("diff_results", {}).get("deleted", "N/A")}
                """
            self._send_email(subject, body, is_failure=False)
            self.logger.info("SnapRaidarr automation completed successfully")
        else:
            subject = "SnapRaidarr - FAILURE"
            body = f"""SnapRaidarr automation failed.

                Start time: {self.start_time}
                End time: {end_time}
                Runtime: {runtime}

                Steps completed: {", ".join(results["steps_completed"])}
                Errors: {", ".join(results["errors"])}

                Please check the logs for more details.
                """
            self._send_email(subject, body, is_failure=True)
            self.logger.error("SnapRaidarr automation failed")


def main() -> None:
    """Execute the main entry point for the application."""
    parser = argparse.ArgumentParser(
        description="SnapRaidarr - SnapRAID Automation for *arr Applications"
    )
    parser.add_argument(
        "-c",
        "--config",
        default="/etc/snapraidarr.conf",
        help="Configuration file path (default: /etc/snapraidarr.conf)",
    )
    parser.add_argument(
        "--create-config",
        action="store_true",
        help="Create a default configuration file and exit",
    )

    args = parser.parse_args()

    if args.create_config:
        # Create config and exit
        automator = SnapRaidarr(args.config)
        return

    try:
        automator = SnapRaidarr(args.config)
        success = automator.run()
        sys.exit(0 if success else 1)

    except SnapRAIDError:
        logging.getLogger("snapraidarr").exception("SnapRAID error occurred")
        sys.exit(1)


if __name__ == "__main__":
    main()
