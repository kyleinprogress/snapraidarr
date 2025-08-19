#!/bin/bash

# Run SnapRaidarr automation in Docker
echo "Starting SnapRaidarr automation..."
docker-compose run --rm snapraidarr

echo "SnapRaidarr automation completed. Exit code: $?"