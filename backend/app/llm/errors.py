class LLMNotConfiguredError(RuntimeError):
    """未配置可用的 LLM 凭证。上层应提示用户配置，禁止伪造内容。"""


class InvalidModelOutputError(ValueError):
    """模型返回内容无法通过契约校验。"""


class WebSearchNotConfiguredError(LLMNotConfiguredError):
    def __init__(self) -> None:
        super().__init__("该任务需要联网资料，请启用网页搜索并配置 TAVILY_API_KEY")


class ResearchUnavailableError(LLMNotConfiguredError):
    def __init__(self) -> None:
        super().__init__("未取得足够的可核验资料，请补充来源或稍后重新搜索")


class InvalidOutlineOutputError(InvalidModelOutputError):
    pass


class InvalidSlideOutputError(InvalidModelOutputError):
    pass


class InvalidSlideEditOutputError(InvalidModelOutputError):
    pass
