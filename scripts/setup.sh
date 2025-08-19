#!/bin/bash

# Create required directories
mkdir -p config logs locks

# Generate default configuration if it doesn't exist
if [ ! -f config/snapraidarr.conf ]; then
    echo "Creating default configuration..."
    docker-compose run --rm snapraidarr --create-config -c /app/config/snapraidarr.conf
fi

# Make run script executable
chmod +x scripts/run-snapraidarr.sh

echo "Setup complete!"
echo "Edit config/snapraidarr.conf and snapraid.conf before running."