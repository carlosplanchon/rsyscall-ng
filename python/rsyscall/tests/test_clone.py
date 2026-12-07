from rsyscall.tests.trio_test_case import TrioTestCase
from rsyscall.tests.utils import do_async_things
from rsyscall.epoller import Epoller
from rsyscall.handle import Task
from rsyscall.memory.allocation_interface import AllocatorInterface, AllocationInterface
from rsyscall.monitor import AsyncSignalfd

from rsyscall.sched import CLONE
from rsyscall.signal import SIG, Sigset
from rsyscall.stdlib import mkdtemp
from rsyscall.sys.mman import MemoryMapping
from rsyscall.sys.signalfd import SignalfdSiginfo
from rsyscall.sys.wait import CalledProcessError
import gc
import os
import trio
import typing as t

class OddAllocator(AllocatorInterface):
    "Puts a one-byte allocation before each allocation, so that none is aligned by luck"
    def __init__(self, inner: AllocatorInterface) -> None:
        self.inner = inner

    async def malloc(self, size: int, alignment: int) -> t.Tuple[MemoryMapping, AllocationInterface]:
        await self.inner.malloc(1, 1)  # left allocated: a few bytes, for one fork
        return await self.inner.malloc(size, alignment)

    def inherit(self, task: Task) -> AllocatorInterface:
        return self.inner.inherit(task)

class TestClone(TrioTestCase):
    async def asyncSetUp(self) -> None:
        self.child = await self.process.clone(CLONE.FILES)

    async def test_exit(self) -> None:
        await self.child.exit(0)

    async def test_nest_exit(self) -> None:
        process = await self.child.clone(CLONE.FILES)
        await process.exit(0)

    async def test_nest_multiple(self) -> None:
        for i in range(5):
            child = await self.child.fork()
            await do_async_things(self, child.epoller, child)
            await child.exit(0)

    async def test_fork_with_odd_allocations(self) -> None:
        """Fork while each allocation of the parent starts one byte past the previous one

        The futex word that tells us when the child exits must be 4-byte aligned:
        FUTEX_WAIT fails on a misaligned one, so the futex process exits at once and the
        child's syscall connection is shut down as if the child had died.

        """
        allocator = self.child.task.allocator
        self.child.task.allocator = OddAllocator(allocator)
        try:
            child = await self.child.fork()
        finally:
            self.child.task.allocator = allocator
        # a futex process that fails has exited by now, and the shutdown has followed
        await trio.sleep(0.1)
        await do_async_things(self, child.epoller, child)
        await child.exit(0)

    async def test_two_children_exec(self) -> None:
        """Start two child and exec in each of them.

        This test would (sometimes) catch a race condition we had where waitpid
        on one child would consume the SIGCHLD for another child, and our logic
        to eagerly call waitid was wrong, so waitpid on the other child would
        block forever.

        """
        thr2 = await self.process.fork()
        cmd = self.child.environ.sh.args('-c', 'true')
        child1 = await self.child.exec(cmd)
        child2 = await thr2.exec(cmd)
        await child1.check()
        await child2.check()

    async def test_async(self) -> None:
        epoller = await Epoller.make_root(self.child.task)
        await do_async_things(self, epoller, self.child)

    async def test_nest_async(self) -> None:
        process = await self.child.clone(CLONE.FILES)
        epoller = await Epoller.make_root(process.task)
        await do_async_things(self, epoller, process)
        await process.exit(0)

    async def test_unshare_async(self) -> None:
        await self.child.unshare(CLONE.FILES)
        process = await self.child.clone(CLONE.FILES)
        epoller = await Epoller.make_root(process.task)
        await process.unshare(CLONE.FILES)
        await do_async_things(self, epoller, process)
        await process.exit(0)

    async def test_exec(self) -> None:
        child = await self.child.exec(self.child.environ.sh.args('-c', 'false'))
        with self.assertRaises(CalledProcessError):
            await child.check()

    async def test_check_in_nursery(self) -> None:
        "We broke this with some concurrency refactoring once"
        child = await self.child.exec(self.child.environ.sh.args('-c', 'sleep inf'))
        self.nursery.start_soon(child.check)

    async def test_nest_exec(self) -> None:
        child = await self.child.fork()
        grandchild = await child.fork()
        cmd = self.child.environ.sh.args('-c', 'true')
        await (await child.exec(cmd)).check()
        await (await grandchild.exec(cmd)).check()

    async def test_mkdtemp(self) -> None:
        async with (await mkdtemp(self.child)):
            pass

    async def test_signal_queue(self) -> None:
        epoller = await Epoller.make_root(self.child.task)
        sigfd = await AsyncSignalfd.make(self.child.task, epoller, Sigset({SIG.INT}))
        sigevent = sigfd.next_signal
        await self.child.pid.kill(SIG.INT)
        await sigevent.wait()

class TestCloneUnshareFiles(TrioTestCase):
    async def asyncSetUp(self) -> None:
        self.child = await self.process.fork()

    async def asyncTearDown(self) -> None:
        await self.child.exit(0)

    async def test_nest_async(self) -> None:
        process = await self.child.fork()
        epoller = await Epoller.make_root(process.task)
        await do_async_things(self, epoller, process)
        await process.exit(0)

class TestCloneCleanup(TrioTestCase):
    "What a clone leaves behind in the parent"
    async def run_true(self) -> None:
        child = await self.process.fork()
        await (await child.exec(child.environ.sh.args('-c', 'true'))).check()

    async def resources(self) -> t.Tuple[int, int]:
        "Our open fds and memory mappings, once rsyscall has closed what it let go of"
        gc.collect()
        await self.process.task.run_fd_table_gc()
        with open("/proc/self/maps") as maps:
            return len(os.listdir("/proc/self/fd")), sum(1 for _ in maps)

    async def test_exec_leaves_nothing_behind(self) -> None:
        "Each clone used to leak our end of its syscall connection and an 8 KiB mapping"
        await self.run_true()
        fds, mappings = await self.resources()
        for _ in range(20):
            await self.run_true()
        # the socket is closed in the background, once epoll has reported the hangup
        with trio.fail_after(5):
            while (await self.resources())[0] > fds:
                await trio.sleep(0.01)
        self.assertLess((await self.resources())[1] - mappings, 10)
