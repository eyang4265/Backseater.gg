"""Persistent personal win-rate graph buttons backed by compact saved aggregates."""
import asyncio
import io
import discord
from . import charts
from .render import make_embed


def build_graph(report, selected):
    """Render counts above and win rates below points; leave absent samples as gaps."""
    if not charts.MATPLOTLIB_AVAILABLE:
        return None
    rows = report[selected]
    with charts._chart_lock:
        fig, ax = charts.plt.subplots(figsize=(9, 4.8), dpi=130)
        try:
            fig.patch.set_facecolor(charts._BACKGROUND)
            ax.set_facecolor(charts._BACKGROUND)
            xs = [r["threshold"] for r in rows]
            ys = [100*r["wins"]/r["games"] if r["games"] else float("nan") for r in rows]
            ax.plot(xs, ys, marker="o", color=charts._TEAM_BLUE)
            for x, y, row in zip(xs, ys, rows):
                if row["games"]:
                    ax.annotate(str(row["games"])+" games", (x, y), xytext=(0, 9),
                                textcoords="offset points", ha="center", color=charts._TEXT, fontsize=8)
                    ax.annotate(f"{y:.2f}%", (x, y), xytext=(0, -12),
                                textcoords="offset points", ha="center", va="top",
                                color=charts._TEXT, fontsize=8)
            ax.set_ylim(-10, 110)
            ax.set_yticks(range(0, 101, 20))
            ax.set_xticks(xs)
            ax.set_ylabel("Win rate (%)", color=charts._TEXT)
            ax.set_xlabel("Minimum game duration (minutes)" if selected == "duration"
                          else "Minimum completed final items (excluding boots)", color=charts._TEXT)
            ax.tick_params(colors=charts._TEXT)
            ax.grid(alpha=.25, color=charts._GRID)
            for spine in ax.spines.values():
                spine.set_color(charts._GRID)
            fig.tight_layout()
            data = io.BytesIO()
            fig.savefig(data, format="png", facecolor=fig.get_facecolor())
            data.seek(0)
            return discord.File(data, filename="winrate.png")
        finally:
            charts.plt.close(fig)


class WinrateView(discord.ui.View):
    """Let any reader switch saved graph data, acknowledging before rendering."""
    def __init__(self, report, title, filters, selected="duration", side="All Sides"):
        super().__init__(timeout=None)
        self.report, self.title, self.filters, self.selected = report, title, filters, selected
        self.side = side
        for key, label in (("duration", "Game Duration"), ("items", "Completed Items")):
            button = discord.ui.Button(label=label, custom_id="winrate:"+key,
                                       style=discord.ButtonStyle.primary if selected == key else discord.ButtonStyle.secondary)
            async def switch(interaction, chosen=key):
                await self.switch_to(interaction, chosen, self.side)
            button.callback = switch
            self.add_item(button)

        if "sides" in self.report:
            for team in ("All Sides", "Blue", "Red"):
                button = discord.ui.Button(
                    label=team, custom_id="winrate:side:"+team, row=1,
                    style=discord.ButtonStyle.primary if side == team else discord.ButtonStyle.secondary,
                )
                async def switch_side(interaction, chosen=team):
                    await self.switch_to(interaction, self.selected, chosen)
                button.callback = switch_side
                self.add_item(button)

    async def switch_to(self, interaction, selected, side):
        """Acknowledge first, then render and save the selected graph and team."""
        await interaction.response.defer()
        view = WinrateView(self.report, self.title, self.filters, selected, side)
        embed, file = await asyncio.to_thread(view.render)
        kwargs = {"embed": embed, "view": view, "attachments": []}
        if file is not None:
            kwargs["file"] = file
        await interaction.edit_original_response(**kwargs)
        from .commands.shared import remember_view_state
        await remember_view_state(interaction.message, "winrate", view.state())

    def state(self):
        """Return compact, serializable graph data and selection."""
        return {"report": self.report, "title": self.title,
                "filters": self.filters, "selected": self.selected, "side": self.side}

    def render(self):
        """Return the selected side record and graph with the same base filters."""
        report = self.report if self.side == "All Sides" else self.report["sides"][self.side]
        games, wins = report["total"]["games"], report["total"]["wins"]
        result = f"{wins/games:.1%} WR · {wins}W–{games-wins}L · {games} games" if games else "No games match these filters."
        if self.report["partial"]:
            result += "\nPartial history — some matches unavailable."
        embed = make_embed(self.filters+" · "+self.side+"\n"+result, title=self.title)
        file = build_graph(report, self.selected) if games else None
        if file is not None:
            embed.set_image(url="attachment://winrate.png")
        elif games:
            embed.add_field(name="Graph unavailable", value="Please try again later.", inline=False)
        return embed, file
