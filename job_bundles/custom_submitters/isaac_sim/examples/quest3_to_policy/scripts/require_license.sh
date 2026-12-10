#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The license gate at the top of every step that starts Isaac Sim or uses the GR00T model.
#
#   bash require_license.sh omniverse|gr00t
#
# Reads the customer's choice from the job environment (NvidiaLicenseChoice): PAI_ACCEPT_NVIDIA_OMNIVERSE_LICENSE
# or PAI_ACCEPT_NVIDIA_GR00T_LICENSE. Fails closed: anything but the exact string "true" exits 1.
set -euo pipefail

case "${1-}" in
  omniverse)
    [ "${PAI_ACCEPT_NVIDIA_OMNIVERSE_LICENSE-}" = true ] && exit 0
    echo "ERROR: this step starts Isaac Sim (Omniverse Kit), which requires accepting NVIDIA's license terms." >&2
    echo "Read https://docs.omniverse.nvidia.com/dev-guide/latest/common/NVIDIA_Omniverse_License_Agreement.html" >&2
    echo "and, if you accept them, resubmit with -p AcceptNvidiaOmniverseLicense=true." >&2
    exit 1 ;;
  gr00t)
    [ "${PAI_ACCEPT_NVIDIA_GR00T_LICENSE-}" = true ] && exit 0
    echo "ERROR: this step downloads and runs the NVIDIA GR00T model, which requires accepting its license." >&2
    echo "Read the model card and license at https://huggingface.co/nvidia/GR00T-N1.7-3B (its backbone is" >&2
    echo "nvidia/Cosmos-Reason2-2B) and, if you accept them, resubmit with -p AcceptNvidiaGr00tModelLicense=true." >&2
    exit 1 ;;
  *) echo "usage: require_license.sh omniverse|gr00t" >&2; exit 64 ;;
esac
