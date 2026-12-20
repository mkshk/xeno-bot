#!/bin/bash

# AI Server Stop Script
# This script stops all services

set -e

echo "Stopping AI Server Stack..."

docker-compose down

echo "AI Server Stack Stopped."
echo ""
echo "Data volumes are preserved. To remove volumes, run:"
echo "  docker-compose down -v"
