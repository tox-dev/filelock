``from filelock import *`` no longer replaces the standard library ``asyncio`` module in the importing namespace with
``filelock.asyncio``. Use ``from filelock import asyncio`` to get the submodule.
