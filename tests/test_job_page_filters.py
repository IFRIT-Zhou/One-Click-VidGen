"""Exercise the real pagination method without starting production services."""
import ast
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest


class JobPageFiltersTests(unittest.TestCase):
    def test_filter_before_pagination_and_user_scope(self):
        tree = ast.parse((Path(__file__).parents[1] / 'backend/app/pipeline.py').read_text(encoding='utf-8'))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'JobStore')
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'list_page')
        namespace = {'Any': object}
        exec(compile(ast.Module(body=[method], type_ignores=[]), '<list_page>', 'exec'), namespace)
        jobs = {}
        for i in range(25):
            name = '目标树' if i < 3 else '其他'
            job = SimpleNamespace(id=str(i), user_id=2 if i == 0 else 1, created_at=i,
                                  request={'project_name': name, 'dynamic_video': i < 3})
            job.snapshot = lambda i=i: {'id': str(i)}
            jobs[str(i)] = job
        store = SimpleNamespace(_lock=threading.Lock(), _jobs=jobs)
        result = namespace['list_page'](store, user_id=1, page=8, search=' 树 ', kind='dynamic')
        self.assertEqual(result['total'], 2)
        self.assertEqual(result['page'], 1)
        self.assertEqual(result['total_pages'], 1)
        self.assertEqual(result['jobs'], [{'id': '2'}, {'id': '1'}])
        self.assertEqual(namespace['list_page'](store, user_id=1, kind='video')['total'], 22)
        self.assertEqual(namespace['list_page'](store, user_id=1, search='不存在')['total'], 0)
