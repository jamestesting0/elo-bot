import interactions as ipy

from elo_bot.config.ids import GUILD_IDS

final = ipy.SlashCommand(name="final", description="Elo Final management commands",
                        scopes=GUILD_IDS, dm_permission=False)

bracket_group = final.group(name="bracket", description="Create and view the Final bracket")
match_group = final.group(name="match", description="View and edit Final results")
predictions_group = final.group(name="predictions", description="View predictions")
betting_group = final.group(name="betting", description="Manage Final betting markets")
