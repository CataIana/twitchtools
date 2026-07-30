class GameUpdateEvent:
    def __init__(self, name: str, timestamp: int):
        self.name = name
        self.timestamp = timestamp
        self.is_title = False
        self.is_game = True

    def __str__(self) -> str:
        return f"(\"{self.name}\", {self.timestamp}, \"game\")"
    
    def __repr__(self) -> str:
        return f"(name={self.name}, timestamp={self.timestamp}, type=game)"


class TitleUpdateEvent:
    def __init__(self, name: str, timestamp: int):
        self.name = name
        self.timestamp = timestamp
        self.is_title = True
        self.is_game = False

    def __str__(self) -> str:
        return f"(\"{self.name}\", {self.timestamp}, \"title\")"

    def __repr__(self) -> str:
        return f"(name={self.name}, timestamp={self.timestamp}, type=title)"