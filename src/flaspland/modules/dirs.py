"""
custom functions for directory management
"""

import os
import re

def create_dirs():
    """
    create directories for the various output file formats and return file_location
    """
    file_types = ['lp/', 'pkl/', 'png/']

    file_location = os.getcwd() + '/envs/'
    os.makedirs(file_location, exist_ok=True)

    for ft in file_types:
        os.makedirs(file_location + ft, exist_ok=True)

    return(file_location)


def find_start(dir, series='env'):
    """
    find the next free number in a series of environments, e.g. env_001--2_2, env_002--2_2, ... or city_001, ...
    only files of that series count, so each name or prefix is numbered on its own
    """
    pattern = re.compile(re.escape(series) + r'_(\d+)(--.*)?\.pkl')
    max_env = 0
    for f in os.listdir(dir + 'pkl/'):
        match = pattern.fullmatch(f)
        if match:
            max_env = max(max_env, int(match[1]))
    return(max_env+1)
