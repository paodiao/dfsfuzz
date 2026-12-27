# This function is used to model the commands
# Created by fuchen Ma in June, 2023

import json
import os
from enum import Enum

class Relation(Enum):
    SELF = "self"
    FATHER = "father"
    SON = "son"
    NREL = "nrel"

class Ano(Enum):
    NORMAL = "normal"
    SUSPEND = "suspend"
    DELAY = "delay"
 

# <op, [Relation1, Relation2], Ano>
# <op, [Relation], Ano>
class Command:
    
    def __init__(self, opcode, relation, ano):
        self.opcode = opcode
        self.relation = relation
        self.ano = ano
    
    # use str(Command) for indexing
    def __str__(self):
        return f"{self.opcode}_{self.relation}_{self.ano}"

    def to_dict(self):
        return {
            "opcode": self.opcode,
            "relation": [relation.value for relation in self.relation],
            "ano": self.ano.value if hasattr(self.ano, "value") else str(self.ano),
        }


_COMMANDS_CACHE = None
_ACTIVE_DFS = None
_DISABLED_BY_DFS = {
    # HMDFS profile enables neither link nor symlink/readlink.
    "hmdfs": frozenset(("symlink", "hardlink")),
    # OrangeFS (pvfs2fuse) does not support hard links.
    "orangefs": frozenset(("hardlink",)),
}


def configure_commands(dfs_type):
    """Select the command pool for the current DFS type.

    The command table is shared by all DFS backends, so filtering happens
    at selection time instead of editing commands.json.
    """
    global _ACTIVE_DFS
    _ACTIVE_DFS = dfs_type


def _commands_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "commands.json")


def read_json():
    with open(_commands_path(), "r", encoding="utf-8") as json_file:
        return json.loads(json_file.read())

def get_commands():
    global _COMMANDS_CACHE
    if _COMMANDS_CACHE is None:
        _COMMANDS_CACHE = read_json()["commands"]
    disabled = _DISABLED_BY_DFS.get(_ACTIVE_DFS, ())
    if disabled:
        return [command for command in _COMMANDS_CACHE
                if command["name"] not in disabled]
    return _COMMANDS_CACHE

def generate_root_command(opname,ano):
    # ano is the elements from the Enum Ano
    # Ano.NORMAL, Ano.SUSPEND, Ano.Delay
    commands = get_commands()
    param = []
    for command in commands:
        if command['name'] != opname:
            continue
        if command['argument_num'] == 1:
            param.append(Relation.SELF)
        else:
            param.append(Relation.SELF)
            param.append(Relation.SELF)
    return Command(opname, param, ano)
