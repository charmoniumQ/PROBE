#!/usr/bin/env bash

set -ex

LD_LIBRARY_PATH="$(nix eval --raw nixpkgs#gcc-unwrapped.lib)/lib:$(nix eval --raw nixpkgs#zlib.out)/lib:${LD_LIBRARY_PATH}"
export LD_LIBRARY_PATH

cd "$(dirname "$(realpath "${BASH_SOURCE[0]}")")"

if [ ! -d benchmark/simple-ml-pipeline/venv ]; then
    python -m venv benchmark/simple-ml-pipeline/venv
    . ./benchmark/simple-ml-pipeline/venv/bin/activate
    pip install --upgrade pip pandas numpy scikit-learn matplotlib seaborn scipy joblib
else
       . ./benchmark/simple-ml-pipeline/venv/bin/activate
fi

#env --chdir ./benchmark/simple-ml-pipeline probe record --output $PWD/probe_log --copy-files eagerly --overwrite sh -c 'python data-acquisition.py && python data-processing.py && python model-training.py'
probe record \
    --copy-files eagerly \
    --overwrite \
    python -c 'import numpy; print(numpy.__file__, numpy.__version__)'
