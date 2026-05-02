from __future__ import annotations

import asyncio
import threading
from typing import Any, Callable
from collections import deque


class EndpointPool:
    
    def __init__(self, pool_type: str):
        self.pool_type = pool_type
        self.endpoints: list[str] = []
        self.current_index = 0
        self.busy_endpoints: set[str] = set()
        self.lock = threading.Lock()
    
    def set_endpoints(self, endpoints: list[str]) -> None:
        with self.lock:
            self.endpoints = list(endpoints)
            self.current_index = 0
            self.busy_endpoints.clear()
    
    def get_endpoints(self) -> list[str]:
        with self.lock:
            return list(self.endpoints)
    
    def get_next_endpoint(self) -> str | None:
        with self.lock:
            if not self.endpoints:
                return None
            
            attempts = 0
            while attempts < len(self.endpoints):
                endpoint = self.endpoints[self.current_index]
                self.current_index = (self.current_index + 1) % len(self.endpoints)
                
                if endpoint not in self.busy_endpoints:
                    self.busy_endpoints.add(endpoint)
                    return endpoint
                
                attempts += 1
            
            endpoint = self.endpoints[self.current_index]
            self.current_index = (self.current_index + 1) % len(self.endpoints)
            return endpoint
    
    def release_endpoint(self, endpoint: str) -> None:
        with self.lock:
            self.busy_endpoints.discard(endpoint)
    
    def execute_with_pool(
        self,
        task_func: Callable[[str], Any],
        on_complete: Callable[[Any], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> Any:
        endpoint = self.get_next_endpoint()
        if not endpoint:
            raise RuntimeError(f"No endpoints available in {self.pool_type} pool")
        
        try:
            result = task_func(endpoint)
            if on_complete:
                on_complete(result)
            return result
        except Exception as e:
            if on_error:
                on_error(e)
            raise
        finally:
            self.release_endpoint(endpoint)


class PoolDispatcher:
    
    def __init__(self):
        self.vectorization_pool = EndpointPool("vectorization")
        self.summarization_pool = EndpointPool("summarization")
    
    def get_pool(self, pool_type: str) -> EndpointPool:
        if pool_type == "vectorization":
            return self.vectorization_pool
        elif pool_type == "summarization":
            return self.summarization_pool
        else:
            raise ValueError(f"Unknown pool type: {pool_type}")
    
    def set_pool_endpoints(self, pool_type: str, endpoints: list[str]) -> None:
        pool = self.get_pool(pool_type)
        pool.set_endpoints(endpoints)
    
    def get_pool_endpoints(self, pool_type: str) -> list[str]:
        pool = self.get_pool(pool_type)
        return pool.get_endpoints()
    
    async def dispatch_async(
        self,
        pool_type: str,
        tasks: list[Callable[[str], Any]],
    ) -> list[Any]:
        pool = self.get_pool(pool_type)
        
        results = []
        for task_func in tasks:
            result = await asyncio.get_event_loop().run_in_executor(
                None,
                pool.execute_with_pool,
                task_func,
            )
            results.append(result)
        
        return results
    
    def dispatch_sync(
        self,
        pool_type: str,
        task_func: Callable[[str], Any],
    ) -> Any:
        pool = self.get_pool(pool_type)
        return pool.execute_with_pool(task_func)


_global_dispatcher: PoolDispatcher | None = None


def get_global_dispatcher() -> PoolDispatcher:
    global _global_dispatcher
    if _global_dispatcher is None:
        _global_dispatcher = PoolDispatcher()
    return _global_dispatcher
