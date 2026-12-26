# agents/base.py

"""角色层约定：只做 LLM 调用与输出解析，不写 AgentState。
状态写入、熔断计数、contracts 放行、stitch、attempt 递增等控制流留在 runtime/handlers。
"""