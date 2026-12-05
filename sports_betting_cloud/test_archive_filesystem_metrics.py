import unittest
from unittest.mock import MagicMock, patch
import archive_filesystem_metrics as m


def sample(mount='/data', project=m.PROJECT, service='db', device='disk', size='2e9', avail='1080000000', ro='0'):
    tags = f'supabase_project_ref="{project}",service_type="{service}",device="{device}",fstype="ext4",mountpoint="{mount}"'
    return '\n'.join(f'node_filesystem_{k}{{{tags}}} {v}' for k,v in [('size_bytes',size),('avail_bytes',avail),('readonly',ro)])


class MetricsTests(unittest.TestCase):
    def test_valid_and_scoped(self):
        rows = m.parse('\n'.join([sample('/'),sample(),sample(project='another'),sample(service='auth')]))
        self.assertEqual(len(rows),2)
        self.assertEqual(rows[1]['available_bytes'],1080000000)
        self.assertEqual(rows[1]['unavailable_pct'],46)
        self.assertIsNone(rows[1]['sample_timestamps_ms']['size_bytes'])

    def test_invalid(self):
        for body in [sample(avail='NaN'),sample(avail='2000000001'),sample(ro='2'),sample(size='0'),sample().splitlines()[0],sample()+'\n'+sample(),sample()+'\n'+sample(device='other'),sample(project='other')]:
            with self.subTest(body=body):
                with self.assertRaises(m.Refused): m.parse(body)

    def test_timestamps(self):
        rows=m.parse('\n'.join(line+' 1796400000000' for line in sample().splitlines()))
        self.assertEqual(rows[0]['sample_timestamps_ms']['readonly'],1796400000000)

    @patch.object(m.http.client,'HTTPSConnection')
    def test_transport(self, factory):
        conn=factory.return_value
        response=conn.getresponse.return_value
        response.status=200
        response.getheader.return_value='identity'
        response.read.return_value=sample().encode()
        rows,n=m.collect('sb_secret_'+'x'*24)
        self.assertEqual(len(rows),1)
        self.assertEqual(n,len(sample().encode()))
        self.assertEqual(conn.request.call_args.args,('GET',m.PATH))
        factory.assert_called_once()
        conn.close.assert_called_once()
        response.read.assert_called_once_with(m.LIMIT+1)

    @patch.object(m.http.client,'HTTPSConnection')
    def test_redirect_and_size(self,factory):
        response=factory.return_value.getresponse.return_value
        response.status=302
        with self.assertRaisesRegex(m.Refused,'302'): m.collect('sb_secret_'+'x'*24)
        response.status=200
        response.getheader.return_value='identity'
        response.read.return_value=b'x'*(m.LIMIT+1)
        with self.assertRaisesRegex(m.Refused,'byte limit'): m.collect('sb_secret_'+'x'*24)

    @patch.object(m.http.client,'HTTPSConnection')
    def test_missing_key(self,factory):
        with self.assertRaises(m.Refused): m.collect('')
        factory.assert_not_called()


if __name__ == '__main__': unittest.main()
