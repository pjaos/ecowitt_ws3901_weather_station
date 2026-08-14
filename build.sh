#!/bin/bash
if [ ! -d "src/ecowitt_ws3901_weather_station/assets" ]; then
    mkdir src/ecowitt_ws3901_weather_station/assets
fi

set -e # Stop on code check or test errors
./check_code.sh # Run some checks on the code before building it
./run_tests.sh
cp pyproject.toml src/ecowitt_ws3901_weather_station/assets
# Use poetry command to build python wheel
poetry --output=linux --clean -vvv build
