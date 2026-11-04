#!/usr/bin/env bash
# init.sh — one-time setup: Python 3.12 venv/ + pinned requirements, frontend, local database.
# Needs the X API credentials in .env (or exported) before it will finish; it stops and says so.
#
#   ./init.sh          set up (reuses venv/ when its Python is 3.12)
#   ./init.sh --help   this message
cd "$(dirname "$0")" || exit 1
case "${1:-}" in
    -h|--help) sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
esac

# Colors for output
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m' # No Color

echo -e "${GREEN}Initializing Twitter Tools...${NC}"

# Function to check Python version
check_python_version() {
    local version
    version=$(python3 -c 'import sys; print(".".join(map(str, sys.version_info[:2])))')
    if [[ $(echo "$version 3.12" | awk '{print ($1 >= $2)}') -eq 0 ]]; then
        echo -e "${RED}Python 3.12 is required, but found version $version${NC}"
        echo -e "${YELLOW}Please install Python 3.12:${NC}"
        echo "  - macOS: brew install python@3.12"
        echo "  - Linux: Use your distribution's package manager"
        echo "  - Windows: Download from python.org"
        exit 1
    fi
    echo -e "${GREEN}Found Python $version${NC}"
}

# Check if Python 3.12 is installed and available
if ! command -v python3.12 &> /dev/null; then
    echo -e "${RED}Python 3.12 is required but not installed.${NC}"
    echo -e "${YELLOW}Please install Python 3.12:${NC}"
    echo "  - macOS: brew install python@3.12"
    echo "  - Linux: Use your distribution's package manager"
    echo "  - Windows: Download from python.org"
    exit 1
fi

# Verify Python version
check_python_version

# Check if Node.js and npm are installed
if ! command -v node &> /dev/null || ! command -v npm &> /dev/null; then
    echo -e "${RED}Node.js and npm are required but not installed. Please install them first.${NC}"
    exit 1
fi

# Remove any existing env directory if it exists (we use venv)
if [ -d "env" ]; then
    echo -e "${YELLOW}Removing old env directory...${NC}"
    rm -rf env
    echo -e "${GREEN}Old env directory removed.${NC}"
fi

# Create virtual environment if it doesn't exist
if [ ! -d "venv" ]; then
    echo -e "${YELLOW}Creating virtual environment with Python 3.12...${NC}"
    python3.12 -m venv venv
    echo -e "${GREEN}Virtual environment created.${NC}"
else
    echo -e "${YELLOW}Virtual environment already exists.${NC}"
    echo -e "${YELLOW}Checking Python version in virtual environment...${NC}"
    source venv/bin/activate
    venv_version=$(python -c 'import sys; print(".".join(map(str, sys.version_info[:2])))')
    if [[ $(echo "$venv_version 3.12" | awk '{print ($1 >= $2)}') -eq 0 ]]; then
        echo -e "${RED}Virtual environment is using Python $venv_version, but 3.12 is required${NC}"
        echo -e "${YELLOW}Removing old virtual environment...${NC}"
        deactivate
        rm -rf venv
        echo -e "${YELLOW}Creating new virtual environment with Python 3.12...${NC}"
        python3.12 -m venv venv
        echo -e "${GREEN}New virtual environment created.${NC}"
    else
        echo -e "${GREEN}Virtual environment is using Python $venv_version${NC}"
    fi
fi

# Activate virtual environment
echo -e "${YELLOW}Activating virtual environment...${NC}"
source venv/bin/activate

# Verify we're using the right Python version in the virtual environment
venv_python_version=$(python -c 'import sys; print(".".join(map(str, sys.version_info[:2])))')
if [[ "$venv_python_version" != "3.12" ]]; then
    echo -e "${RED}Error: Virtual environment is using Python $venv_python_version instead of 3.12${NC}"
    echo -e "${YELLOW}Please remove the venv directory and run init.sh again:${NC}"
    echo "    rm -rf venv"
    echo "    ./init.sh"
    exit 1
fi

# Install/upgrade pip and requirements
echo -e "${YELLOW}Upgrading pip and installing requirements...${NC}"
python -m pip install --upgrade pip
if [ -f "requirements-dev.txt" ]; then
    pip install -r requirements-dev.txt
else
    echo -e "${RED}requirements-dev.txt not found. Please create one with your dependencies.${NC}"
    exit 1
fi

# Load .env file if present, but do not overwrite existing env vars
if [ -f ".env" ]; then
    set -a
    source .env
    set +a
fi

# Function to validate Twitter credentials from environment variables
validate_twitter_credentials() {
    echo -e "${YELLOW}Validating Twitter credentials from environment...${NC}"
    required_vars=(
        "TWITTER_API_KEY"
        "TWITTER_API_SECRET"
        "TWITTER_ACCESS_TOKEN"
        "TWITTER_ACCESS_TOKEN_SECRET"
        "TWITTER_BEARER_TOKEN"
    )
    missing_vars=()
    for var in "${required_vars[@]}"; do
        if [ -z "${!var}" ]; then
            missing_vars+=("$var")
        fi
    done
    if [ ${#missing_vars[@]} -ne 0 ]; then
        echo -e "${RED}Error: Missing required Twitter credentials in environment or .env:${NC}"
        for var in "${missing_vars[@]}"; do
            echo -e "${RED}  - $var${NC}"
        done
        echo -e "\n${YELLOW}Please export these variables in your shell or add them to your .env file and source it.${NC}"
        return 1
    fi
    echo -e "${GREEN}Twitter credentials validated successfully from environment or .env${NC}"
    return 0
}

# Validate Twitter credentials
if ! validate_twitter_credentials; then
    echo -e "${RED}Twitter credential validation failed. Please fix the issues above and run init.sh again${NC}"
    exit 1
fi

# Create data directory for local storage
if [ ! -d "data" ]; then
    echo -e "${YELLOW}Creating data directory for local storage...${NC}"
    mkdir -p data
    echo -e "${GREEN}Data directory created.${NC}"
fi

# Set up frontend if it doesn't exist
if [ ! -d "frontend" ]; then
    echo -e "${YELLOW}Setting up React frontend with Vite...${NC}"
    npm create vite@latest frontend -- --template react-ts
    cd frontend
    npm install
    # Add additional frontend dependencies
    npm install @tanstack/react-query axios @mantine/core @mantine/hooks @emotion/react
    cd ..
    echo -e "${GREEN}Frontend setup complete.${NC}"
fi

# Create frontend .env file if it doesn't exist
if [ ! -f "frontend/.env" ]; then
    echo -e "${YELLOW}Creating frontend .env file...${NC}"
    cat > frontend/.env << EOL
VITE_API_URL=http://localhost:8000
EOL
    echo -e "${GREEN}Frontend .env file created.${NC}"
fi

echo "Resetting and initializing the local database..."
./data/reset_db.sh

echo "Loading Twitter archive data into the database..."
python scripts/load_local_data.py

echo "Database is ready and loaded with your Twitter archive!"

echo -e "${GREEN}Initialization complete!${NC}"
echo -e "${YELLOW}Next steps:${NC}"
echo "1. Fill in your Twitter API credentials in the .env file"
echo "2. Activate the virtual environment: source venv/bin/activate"
echo "3. Start the development servers: ./run.sh"
echo -e "\n${YELLOW}Project structure:${NC}"
echo "├── src/              # Backend Python code"
echo "├── frontend/         # React frontend"
echo "├── data/            # Local data storage"
echo "├── .env             # Backend environment variables"
echo "└── frontend/.env    # Frontend environment variables"
echo -e "\n${YELLOW}Python version:${NC}"
echo "Using Python 3.12 in virtual environment"
