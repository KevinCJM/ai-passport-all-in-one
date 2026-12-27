"""Service contracts without a microphone, account RPC or network calls."""
import base64,json,sys,time,threading
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch,Mock,MagicMock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from passport_services import Services
import passport_services
from urllib.error import HTTPError

class ServiceTests(TestCase):
    def test_weather_returns_structured_values_for_home_cards(self):
        service=Services.__new__(Services);service.settings={'ip_location_allowed':True}
        service.details={'weather':{'retrieved':time.time(),'location':{'city':'杭州','region':'浙江','country':'中国'},'weather':{'temperature_2m':24.7,'relative_humidity_2m':85,'weather_code':51},'air':{'us_aqi':161},'daily':{'temperature_2m_min':[21],'temperature_2m_max':[31]}}}
        with patch('passport_services.fetch_json') as network:data=service.weather()
        network.assert_not_called()
        self.assertEqual(data['weather'],{'city':'杭州','condition':'小毛毛雨','temperature':24.7,'minimum':21,'maximum':31,'humidity':85,'code':51,'aqi':161})
    def test_voice_input_needs_keyboard_permission(self):
        service=Services.__new__(Services);service.details={}
        for accessibility,posting in [(False,False),(True,False),(False,True)]:
            service.helper=Mock(return_value={'accessibility':accessibility,'post_event_access':posting})
            with self.assertRaises(PermissionError):service.require_dictation_permissions()
            service.helper.assert_called_once_with('status')
        service.helper=Mock(return_value={'accessibility':True,'post_event_access':True})
        service.require_dictation_permissions()

    def test_monitor_has_cpu_memory_swap_and_rates_without_process_names(self):
        service=Services.__new__(Services);service.details={};service.previous_net=(8,NS(bytes_sent=100,bytes_recv=200))
        with patch('passport_services.time.monotonic',return_value=10),patch('passport_services.psutil.cpu_percent',return_value=42.4),patch('passport_services.psutil.virtual_memory',return_value=NS(total=1000,available=300,percent=70)),patch('passport_services.psutil.swap_memory',return_value=NS(used=50)),patch('passport_services.psutil.net_io_counters',return_value=NS(bytes_sent=300,bytes_recv=600)),patch('passport_services.psutil.process_iter') as processes:
            data=service.monitor()
        self.assertLessEqual({'cpu':42,'ram':70,'memory_total':1000,'memory_used':700,'net_up':100,'net_down':200}.items(),data['metrics'].items())
        processes.assert_not_called();self.assertNotIn('top_processes',service.details['monitor'])

    def test_monitor_runs_without_os_getloadavg(self):
        # Windows has no os.getloadavg; using it failed 电脑状态 with 「连接已断开，请重试」 on every read.
        service=Services.__new__(Services);service.details={};service.previous_net=(8,NS(bytes_sent=0,bytes_recv=0))
        saved=passport_services.os.__dict__.pop('getloadavg',None)
        try:data=service.monitor()
        finally:
            if saved:passport_services.os.getloadavg=saved
        self.assertIn('cpu',data['metrics'])

    def test_cloud_connection_survives_other_foreground_app(self):
        service=Services.__new__(Services);service.active=(1,1);service.current_request=None
        service.dictation_ble=NS(close=Mock());service.stop_media=Mock()
        service.audio=NS(stop_microphone=Mock(),drain=Mock(),activate=Mock(),callback=None)
        service.sim=NS(physical_device=True);service.monitor=Mock(return_value={})
        cloud=NS(suspend=Mock(),resume=Mock(),stats={'stt':'','answer':''},listening=False)
        service.cloud=cloud;service.hello_ready=lambda:True
        service.response({'app':5,'generation':2,'operation':'enter','request':1})
        service.response({'app':1,'generation':3,'operation':'enter','request':2})
        self.assertIs(service.cloud,cloud);self.assertEqual(cloud.resume.call_args.args[0],3)
