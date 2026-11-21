from datetime import datetime
import queue
def stamp():return datetime.now().astimezone().isoformat()
class MeasuredQueue(queue.Queue):
    def __init__(self,size):super().__init__(size);self.high_water=0
    def _put(self,item):
        super()._put(item);self.high_water=max(self.high_water,self._qsize())
