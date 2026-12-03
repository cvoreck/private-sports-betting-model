"""Compatibility entry point for the existing manual calibration workflow.

Use the maintained read-only rolling calibration implementation and retain the
artifact filename expected by the legacy workflow. No model promotion.
"""
from rolling_calibration_audit import main

if __name__ == '__main__':
    main(output_path='sports_edge_calibration_audit.json')
